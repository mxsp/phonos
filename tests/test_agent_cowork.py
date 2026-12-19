"""Tests for the Copilot cowork features (mxgpt parity): workspace, memory, approvals,
subagents, plans, endpoint profiles, science calculators, terminal bridge and the enable gate."""
from __future__ import annotations

import io
import json
import os
import tarfile
import tempfile
import threading
import time

import pytest

os.environ.setdefault("ENABLE_COPILOT", "true")

from production.database import init_db  # noqa: E402
from production.main import app  # noqa: E402
from phonos_app.helpers.database import get_db  # noqa: E402


@pytest.fixture()
def cowork(monkeypatch, tmp_path, isolated_chat_warmup):
    monkeypatch.setitem(app.config, "ENABLE_COPILOT_ENV", True)
    monkeypatch.setenv("PHONOS_DATA_DIR", str(tmp_path / "data"))
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    app.config.update(TESTING=True, DATABASE_FILE=path, DATABASE_URL="sqlite:///" + path)
    from phonos_app.agent import db as agent_db

    agent_db._READY.clear()
    with app.app_context():
        init_db()
        db = get_db()
        for name, admin in (("coadmin", 1), ("cosci", 0)):
            db.execute(
                "INSERT INTO users (user_id, username, plan, credits, is_admin, storage_quota, storage_used) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (name, name, "free", 100, admin, 10_000_000, 0),
            )
        db.commit()
        ids = {row["username"]: row["id"] for row in db.execute("SELECT id, username FROM users").fetchall()}
    client = app.test_client()

    def login(name: str):
        with client.session_transaction() as session:
            session.clear()
            session["user_id"] = ids[name]
            session["username"] = name
            session["is_admin"] = name == "coadmin"

    login("coadmin")
    yield client, ids, login
    try:
        os.unlink(path)
    except OSError:
        pass


def _tool(client, name, arguments=None):
    response = client.post(f"/api/agent/tools/{name}/run", json={"arguments": arguments or {}, "context": {}})
    return response.status_code, response.get_json()


def _events(body: str) -> list[dict]:
    out = []
    for block in body.split("\n\n"):
        for line in block.splitlines():
            if line.startswith("data:"):
                out.append(json.loads(line[5:].strip()))
    return out


def _chat(client) -> int:
    return client.post("/api/agent/chats", json={}).get_json()["chat"]["id"]


def _script(steps):
    """A fake provider: each call yields the next scripted step (text or tool calls)."""
    calls = {"n": 0}

    def fake_stream(**_kwargs):
        index = min(calls["n"], len(steps) - 1)
        calls["n"] += 1
        step = steps[index]
        if isinstance(step, str):
            yield {"type": "text", "text": step}
            yield {"type": "done", "tool_calls": [], "usage": {"prompt_tokens": 3, "completion_tokens": 2}}
        else:
            yield {"type": "done", "tool_calls": [
                {"id": f"c{index}_{i}", "type": "function",
                 "function": {"name": name, "arguments": json.dumps(args)}}
                for i, (name, args) in enumerate(step)
            ], "usage": {}}

    return fake_stream


# ---------------------------------------------------------------------------
def test_catalog_has_cowork_tools_and_unique_names(cowork):
    client, _, login = cowork
    from phonos_app.agent.tools import TOOL_SPECS, TOOLS

    assert len(TOOLS) == len(TOOL_SPECS), "duplicate tool names"
    for name in ("ws_write", "save_note", "run_command", "delegate_parallel", "update_plan",
                 "pubmed_search", "uniprot_entry", "pdb_entry", "pubchem_compound", "solution_calc"):
        assert name in TOOLS
    catalog = {t["name"]: t for t in client.get("/api/agent/tools").get_json()["tools"]}
    assert catalog["run_command"]["approval"] is True
    assert catalog["run_command"]["available"] is True
    login("cosci")
    catalog = {t["name"]: t for t in client.get("/api/agent/tools").get_json()["tools"]}
    # 2026-12-18: every user may run code in the isolated sandbox; the Phonos Shell / phonos CLI stay admin-only
    assert catalog["run_command"]["available"] is True and catalog["run_python"]["available"] is True
    assert catalog["phonos_cli"]["available"] is False
    status, data = _tool(client, "phonos_cli", {"args": "models"})
    assert status == 400 and "administrators" in data["message"]


def test_workspace_tools_and_undo(cowork):
    client, _, _ = cowork
    status, data = _tool(client, "ws_write", {"path": "analysis/notes.md", "content": "alpha\nbeta\n"})
    assert status == 200 and data["result"]["created"] is True
    status, data = _tool(client, "ws_edit", {"path": "analysis/notes.md", "find": "beta", "replace": "gamma"})
    assert status == 200
    status, data = _tool(client, "ws_read", {"path": "analysis/notes.md"})
    assert data["result"]["content"] == "alpha\ngamma"
    status, data = _tool(client, "ws_search", {"query": "gamma"})
    assert data["result"]["hits"][0]["path"] == "analysis/notes.md"
    status, data = _tool(client, "ws_write", {"path": "../escape.txt", "content": "x"})
    assert status == 400

    changes = client.get("/api/agent/changes").get_json()["changes"]
    assert [c["tool"] for c in changes][:2] == ["ws_edit", "ws_write"]
    # Undo the edit, then the creation.
    assert client.post(f"/api/agent/changes/{changes[0]['id']}/revert").status_code == 200
    assert client.get("/api/agent/workspace/file?path=analysis/notes.md").get_json()["content"] == "alpha\nbeta"
    # Undoing twice is refused; undoing creation removes the file.
    assert client.post(f"/api/agent/changes/{changes[0]['id']}/revert").status_code == 409
    assert client.post(f"/api/agent/changes/{changes[1]['id']}/revert").status_code == 200
    listing = client.get("/api/agent/workspace?path=analysis").get_json()
    assert listing["entries"] == []

    # Compare-and-set: a newer user edit blocks undo of the older change.
    _tool(client, "ws_write", {"path": "x.txt", "content": "one"})
    change_id = client.get("/api/agent/changes").get_json()["changes"][0]["id"]
    client.put("/api/agent/workspace/file", json={"path": "x.txt", "content": "two"})
    assert client.post(f"/api/agent/changes/{change_id}/revert").status_code == 409

    # Upload + download
    response = client.post("/api/agent/workspace/upload", data={
        "path": "uploads", "files": (io.BytesIO(b">seq\nACDE\n"), "s.fasta")},
        content_type="multipart/form-data")
    assert response.status_code == 200
    response = client.get("/api/agent/workspace/file?path=uploads/s.fasta&download=1")
    assert response.data == b">seq\nACDE\n"


def test_workspaces_are_private(cowork):
    client, _, login = cowork
    _tool(client, "ws_write", {"path": "secret.txt", "content": "admin only"})
    login("cosci")
    assert client.get("/api/agent/workspace").get_json()["entries"] == []
    assert client.get("/api/agent/workspace/file?path=secret.txt").status_code == 400


def test_memory_notes(cowork):
    client, ids, _ = cowork
    status, data = _tool(client, "save_note", {"title": "Buffer", "content": "Use 50 mM HEPES pH 7.4", "pinned": True})
    assert status == 200
    _tool(client, "save_note", {"title": "Buffer", "content": "plus 150 mM NaCl", "append": True})
    status, data = _tool(client, "read_note", {"title": "buffer"})
    assert "HEPES" in data["result"]["note"]["content"] and "NaCl" in data["result"]["note"]["content"]
    notes = client.get("/api/agent/notes").get_json()["notes"]
    assert len(notes) == 1 and notes[0]["pinned"] is True
    with app.app_context():
        from phonos_app.agent import notes as notes_store

        block = notes_store.prompt_block(get_db(), ids["coadmin"])
    assert "[pinned] Buffer" in block
    assert client.delete(f"/api/agent/notes/{notes[0]['id']}").status_code == 200


def test_lab_maths(cowork):
    client, _, _ = cowork
    _, data = _tool(client, "convert_units", {"value": 1, "from_unit": "mM", "to_unit": "mg/mL", "molecular_weight": 180.16})
    assert abs(data["result"]["result"] - 0.18016) < 1e-9
    _, data = _tool(client, "convert_units", {"value": 25, "from_unit": "C", "to_unit": "K"})
    assert abs(data["result"]["result"] - 298.15) < 1e-9
    _, data = _tool(client, "convert_units", {"value": 1, "from_unit": "kcal/mol", "to_unit": "kJ/mol"})
    assert abs(data["result"]["result"] - 4.184) < 1e-9
    _, data = _tool(client, "solution_calc", {"molecular_weight": 58.44, "volume_ml": 100, "concentration_mM": 150})
    assert abs(data["result"]["mass_mg"] - 876.6) < 1e-6
    _, data = _tool(client, "protein_extinction", {"sequence": "WYC", "a280": 0.5})
    assert data["result"]["epsilon_280_reduced"] == 6990
    _, data = _tool(client, "statistics_summary", {"values": [1, 2, 3, 4], "compare_with": [2, 3, 4, 5]})
    assert data["result"]["mean"] == 2.5 and "welch_t_test" in data["result"]


def test_plan_event_and_prefs(cowork, monkeypatch):
    client, _, _ = cowork
    import phonos_app.agent.runner as runner

    monkeypatch.setattr(runner, "stream_completion", _script([
        [("update_plan", {"steps": [{"step": "Fetch UniProt", "status": "in_progress"}, "Summarize"]})],
        "Plan is set.",
    ]))
    chat_id = _chat(client)
    events = _events(client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": "plan it"}).data.decode())
    plan = [e for e in events if e["type"] == "plan"]
    assert plan and plan[0]["steps"][1] == {"step": "Summarize", "status": "pending"}
    prefs = client.get(f"/api/agent/chats/{chat_id}").get_json()["prefs"]
    assert prefs["plan"][0]["step"] == "Fetch UniProt"


def _decide_when_pending(decision: str, stop: threading.Event):
    from phonos_app.agent import approvals

    def worker():
        while not stop.is_set():
            with approvals._LOCK:
                pending = [(k, v) for k, v in approvals._MEMORY.items() if v.startswith("pending:")]
            for key, value in pending:
                approvals.decide(key, int(value.split(":")[1]), decision)
            time.sleep(0.05)

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    return thread


@pytest.fixture()
def fake_shell(monkeypatch):
    import phonos_app.agent.shell_exec as shell_exec
    import phonos_app.agent.locks as locks

    monkeypatch.setattr(locks, "redis_client", lambda: None)
    import phonos_app.agent.approvals as approvals

    monkeypatch.setattr(approvals, "redis_client", lambda: None)
    monkeypatch.setattr(shell_exec, "availability", lambda is_admin, *a, **kw: {"available": bool(is_admin), "reason": ""})
    ran = []

    def fake_run(db, **kwargs):
        ran.append(kwargs["command"])
        return {"exit_code": 0, "output": "hello\n", "truncated": False, "timed_out": False, "stopped": False,
                "command": kwargs["command"], "duration_s": 0.1, "workdir": "~/copilot",
                "files_changed": [], "files_deleted": [], "files_skipped": []}

    monkeypatch.setattr(shell_exec, "run", fake_run)
    return ran


def test_approval_deny_and_approve(cowork, monkeypatch, fake_shell):
    client, _, _ = cowork
    import phonos_app.agent.runner as runner

    script = [[("run_command", {"command": "echo hello"})], "done"]
    for decision, expect_ran in (("deny", 0), ("approve", 1)):
        monkeypatch.setattr(runner, "stream_completion", _script(script))
        chat_id = _chat(client)
        client.put(f"/api/agent/chats/{chat_id}/prefs", json={"privilege_level": "ask", "work_mode": "semi"})
        stop = threading.Event()
        _decide_when_pending(decision, stop)
        try:
            body = client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": "run it"}).data.decode()
        finally:
            stop.set()
        events = _events(body)
        approval = [e for e in events if e["type"] == "approval"]
        assert approval and approval[0]["summary"] == "echo hello"
        result = [e for e in events if e["type"] == "approval_result"][0]
        assert result["decision"] == decision
        assert len(fake_shell) == expect_ran
        tool = [e for e in events if e["type"] == "tool_result"][0]
        assert tool["ok"] is (decision == "approve")


def test_auto_mode_skips_approval_admin_only(cowork, monkeypatch, fake_shell):
    client, _, login = cowork
    import phonos_app.agent.runner as runner

    chat_id = _chat(client)
    assert client.put(f"/api/agent/chats/{chat_id}/prefs", json={"permission": "auto"}).status_code == 200
    monkeypatch.setattr(runner, "stream_completion", _script([[("phonos_cli", {"args": "models"})], "ok"]))
    events = _events(client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": "x"}).data.decode())
    assert not [e for e in events if e["type"] == "approval"]
    assert fake_shell == ["phonos models"]
    # Shell syntax is refused by phonos_cli.
    status, data = _tool(client, "phonos_cli", {"args": "models; rm -rf /"})
    assert status == 400
    login("cosci")
    other = _chat(client)
    assert client.put(f"/api/agent/chats/{other}/prefs", json={"permission": "auto"}).status_code == 403


def test_approval_endpoint_checks_chat(cowork):
    client, _, _ = cowork
    from phonos_app.agent import approvals

    chat_id = _chat(client)
    other = _chat(client)
    approval_id = approvals.create(chat_id)
    assert client.post(f"/api/agent/approvals/{approval_id}", json={"chat_id": other, "decision": "approve"}).status_code == 409
    assert client.post(f"/api/agent/approvals/{approval_id}", json={"chat_id": chat_id, "decision": "approve"}).status_code == 200
    assert approvals.poll(approval_id) == "approve"
    assert client.post(f"/api/agent/approvals/{approval_id}", json={"chat_id": chat_id, "decision": "deny"}).status_code == 409


def test_parallel_subagents_stream(cowork, monkeypatch):
    client, _, _ = cowork
    import phonos_app.agent.llm as llm
    import phonos_app.agent.runner as runner

    monkeypatch.setattr(runner, "stream_completion", _script([
        [("delegate_parallel", {"tasks": [
            {"task": "Compute 6*7", "role": "analyst"},
            {"task": "Summarize HEPES", "role": "summarizer"},
        ]})],
        "Both helpers answered.",
    ]))

    def sub_stream(**kwargs):
        system = kwargs["messages"][0]["content"]
        has_tool_result = any(m["role"] == "tool" for m in kwargs["messages"])
        if "Analyst" in system and not has_tool_result:
            yield {"type": "done", "tool_calls": [{"id": "t1", "type": "function", "function": {
                "name": "calculate", "arguments": json.dumps({"expression": "6*7"})}}], "usage": {}}
            return
        yield {"type": "text", "text": "Answer: 42" if "Analyst" in system else "HEPES is a buffer."}
        yield {"type": "done", "tool_calls": [], "usage": {"prompt_tokens": 1, "completion_tokens": 1}}

    monkeypatch.setattr(llm, "stream_completion", sub_stream)
    chat_id = _chat(client)
    events = _events(client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": "go"}).data.decode())
    starts = [e for e in events if e["type"] == "subagent_start"]
    dones = [e for e in events if e["type"] == "subagent_done"]
    tools = [e for e in events if e["type"] == "subagent_tool"]
    assert len(starts) == 2 and len(dones) == 2 and all(d["ok"] for d in dones)
    assert tools and tools[0]["name"] == "calculate"
    result = [e for e in events if e["type"] == "tool_result"][0]
    assert result["ok"] is True and "42" in result["preview"]


def test_subagent_works_in_the_given_project_and_chat(cowork, monkeypatch):
    _, ids, _ = cowork
    import phonos_app.agent.llm as llm
    import phonos_app.agent.tools as tool_registry
    from phonos_app.agent import subagents
    from phonos_app.agent.project_scope import ProjectScope

    seen = {}

    def sub_stream(**kwargs):
        seen.setdefault("system", kwargs["messages"][0]["content"])
        if not any(m["role"] == "tool" for m in kwargs["messages"]):
            yield {"type": "done", "tool_calls": [{"id": "t1", "type": "function", "function": {
                "name": "calculate", "arguments": json.dumps({"expression": "1+1"})}}], "usage": {}}
            return
        yield {"type": "text", "text": "Two."}
        yield {"type": "done", "tool_calls": [], "usage": {}}

    def fake_execute(ctx, name, args, web_enabled=True):
        seen["ctx"] = ctx
        return {"ok": True, "value": 2}

    monkeypatch.setattr(llm, "stream_completion", sub_stream)
    monkeypatch.setattr(tool_registry, "execute_tool", fake_execute)
    scope = ProjectScope(project_id=5, user_id=ids["coadmin"], path="/p/copilot", project_path="/p",
                         name="Kinase screen")
    events: list[dict] = []
    result = subagents.run_one(
        app=app, user={"id": ids["coadmin"], "username": "coadmin", "is_admin": True}, task="Check 1+1",
        role="reviewer", context_text="", profile_id=None, model="m", web_enabled=False, reasoning_effort=None,
        emit=events.append, should_stop=lambda: False, sub_id="s1", scope=scope, chat_id=42)
    assert result["ok"] and result["answer"] == "Two." and result["role"] == "reviewer"
    ctx = seen["ctx"]
    assert ctx.extras["scope"] is scope and ctx.extras["subagent"] is True and ctx.chat_id == 42
    assert 'project "Kinase screen"' in seen["system"] and "Reviewer" in seen["system"]
    assert f"{subagents.SUB_MAX_STEPS} tool steps" in seen["system"]
    assert events[0]["type"] == "subagent_start" and events[-1]["type"] == "subagent_done"
    # Helpers stay read-only, and the reviewer role is offered to the model.
    names = set(subagents.sub_tool_names())
    assert not names & {"ws_write", "run_python", "run_model", "library_add", "delegate_task", "delegate_parallel"}
    from phonos_app.agent.tools import TOOLS

    assert "reviewer" in TOOLS["delegate_task"].parameters["properties"]["role"]["enum"]


def test_profiles_and_chat_prefs(cowork):
    client, _, login = cowork
    response = client.post("/api/agent/profiles", json={
        "id": "local", "label": "Local Ollama", "base_url": "http://127.0.0.1:11434/v1",
        "model": "qwen3:8b", "fast_model": "qwen3:1.7b", "api_key": "sk-test-not-shown"})
    assert response.status_code == 200
    profiles = response.get_json()["profiles"]
    local = [p for p in profiles if p["id"] == "local"][0]
    assert local["model"] == "qwen3:8b" and "api_key" not in local
    assert "sk-test" not in json.dumps(profiles)
    chat_id = _chat(client)
    data = client.put(f"/api/agent/chats/{chat_id}/prefs", json={"profile": "local", "effort": "high"}).get_json()
    assert data["prefs"] == {"profile": "local", "effort": "high", "work_mode": "baller"}
    assert client.put(f"/api/agent/chats/{chat_id}/prefs", json={"profile": "nope"}).status_code == 422
    with app.app_context():
        from phonos_app.agent import settings as s

        info = s.provider(get_db(), "local")
    assert info["base_url"] == "http://127.0.0.1:11434/v1" and info["api_key"] == "sk-test-not-shown"
    login("cosci")
    assert client.post("/api/agent/profiles", json={"id": "x", "base_url": "http://a.b"}).status_code == 403
    login("coadmin")
    assert client.delete("/api/agent/profiles/local").status_code == 200
    assert client.delete("/api/agent/profiles/default").status_code == 404


def test_enable_gate(cowork, monkeypatch):
    client, _, login = cowork
    monkeypatch.setitem(app.config, "ENABLE_COPILOT_ENV", None)
    from phonos_app.agent import settings as s

    s._ENABLED_CACHE.clear()
    login("cosci")
    assert client.get("/agent").status_code == 404
    assert client.get("/api/agent/config").status_code == 404
    login("coadmin")
    assert client.get("/agent").status_code == 200
    config = client.get("/api/agent/config").get_json()
    assert config["settings"]["enabled"] is False
    assert client.post("/api/agent/enabled", json={"enabled": True}).get_json()["enabled"] is True
    s._ENABLED_CACHE.clear()
    login("cosci")
    assert client.get("/agent").status_code == 200
    monkeypatch.setitem(app.config, "ENABLE_COPILOT_ENV", False)
    assert client.get("/agent").status_code == 404
    login("coadmin")
    assert client.post("/api/agent/enabled", json={"enabled": True}).status_code == 409


def test_shell_sync_and_demux(cowork, tmp_path):
    _, ids, _ = cowork
    from phonos_app.agent import shell_exec, workspace

    uid = ids["coadmin"]
    with app.app_context():
        db = get_db()
        workspace.write_text(db, uid, "keep.txt", "keep")
        workspace.write_text(db, uid, "gone.txt", "bye")
        pushed = workspace.snapshot(uid)
        packed = workspace.pack(uid)
        names = tarfile.open(fileobj=io.BytesIO(packed)).getnames()
        assert "copilot/keep.txt" in names and all(n.startswith("copilot") for n in names)
        # Simulate the container: gone.txt removed, keep.txt changed, out/result.csv created.
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as tar:
            for name, data in (("copilot/keep.txt", b"changed"), ("copilot/out/result.csv", b"a,b\n1,2\n"),
                               ("copilot/../evil.txt", b"x")):
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        synced = workspace.unpack(db, uid, buffer.getvalue(), pushed=pushed)
    assert sorted(synced["changed"]) == ["keep.txt", "out/result.csv"]
    assert synced["deleted"] == ["gone.txt"]
    assert not os.path.exists(os.path.join(workspace.root(uid), "..", "evil.txt"))

    frames = bytearray()
    for stream, text in ((1, b"out "), (2, b"err"), (1, b"!")):
        frames += bytes([stream, 0, 0, 0]) + len(text).to_bytes(4, "big") + text
    chunks: list[bytes] = []
    rest = shell_exec._demux(frames[:-3], chunks)
    rest.extend(frames[-3:])
    rest = shell_exec._demux(rest, chunks)
    assert b"".join(chunks) == b"out err!" and not rest


# ---------------------------------------------------------------------------
# project integration: chats, workspace, .mxt transcripts, databases
# ---------------------------------------------------------------------------
@pytest.fixture()
def project(cowork, tmp_path):
    client, ids, login = cowork
    app.config["JOB_OUTPUT_DIR_FALLBACK"] = str(tmp_path / "outputs")
    with app.app_context():
        db = get_db()
        db.execute("INSERT INTO projects (name, description, creator_id, project_type) VALUES (%s, %s, %s, %s)",
                   ("Kinase screen", "", ids["coadmin"], "private"))
        db.commit()
        pid = db.execute("SELECT id FROM projects WHERE name = 'Kinase screen'").fetchone()["id"]
    return client, ids, login, pid


def _project_files(pid):
    with app.app_context():
        return {row["name"]: dict(row) for row in get_db().execute(
            "SELECT id, name, path, size, notes FROM files WHERE project_id = %s", (pid,)).fetchall()}


def test_runner_gives_subagents_the_chat_and_its_project(project, monkeypatch):
    client, _, _, pid = project
    import phonos_app.agent.runner as runner
    from phonos_app.agent import subagents

    monkeypatch.setattr(runner, "stream_completion", _script([
        [("delegate_task", {"task": "Review the plan", "role": "reviewer"})],
        "Reviewed.",
    ]))
    captured = {}

    def fake_run_many(**kwargs):
        captured.update(kwargs)
        yield {"type": "_results", "results": [
            {"sub_id": "x-1", "ok": True, "role": "reviewer", "task": "Review the plan", "answer": "Looks fine."}]}

    monkeypatch.setattr(subagents, "run_many", fake_run_many)
    chat_id = client.post("/api/agent/chats", json={"project_id": pid}).get_json()["chat"]["id"]
    events = _events(client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": "go"}).data.decode())
    assert captured["chat_id"] == chat_id
    assert captured["scope"] is not None and captured["scope"].project_id == pid
    assert captured["tasks"] == [{"task": "Review the plan", "role": "reviewer", "context": None}]
    result = [e for e in events if e["type"] == "tool_result"][0]
    assert result["ok"] is True and "Looks fine." in result["preview"]


def test_project_chat_workspace_and_mxt(project, monkeypatch):
    client, ids, _, pid = project
    import phonos_app.agent.runner as runner

    response = client.post("/api/agent/chats", json={"project_id": pid})
    assert response.status_code == 201
    chat = response.get_json()["chat"]
    assert chat["project_id"] == pid and chat["project_name"] == "Kinase screen"
    seen = {}
    calls = {"n": 0}
    script = _script([[("ws_write", {"path": "notes/plan.md", "content": "# Plan\n"})], "Saved."])

    def scripted(**kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            seen["prompt"] = kwargs["messages"][0]["content"]
        return script(**kwargs)

    monkeypatch.setattr(runner, "stream_completion", scripted)
    body = client.post(f"/api/agent/chats/{chat['id']}/messages", json={"message": "write my plan"}).data.decode()
    assert "event: done" in body
    assert 'Project: "Kinase screen"' in seen["prompt"]
    files = _project_files(pid)
    assert "plan.md" in files and files["plan.md"]["path"].endswith(os.path.join("copilot", "notes", "plan.md"))
    mxt = [name for name in files if name.endswith(".mxt")]
    assert len(mxt) == 1 and files[mxt[0]]["path"].endswith(os.path.join("chat", mxt[0]))
    data = json.loads(open(files[mxt[0]]["path"], encoding="utf-8").read())
    assert data["format"] == "phonos-copilot-transcript" and data["project_id"] == pid
    assert [m["role"] for m in data["messages"]][:2] == ["user", "assistant"]
    # The browser never sees the server path of the transcript.
    prefs = client.get(f"/api/agent/chats/{chat['id']}").get_json()["prefs"]
    assert "path" not in prefs["transcript"] and prefs["transcript"]["name"] == mxt[0]
    # Project workspace API + chat list filter
    listing = client.get(f"/api/agent/workspace?project={pid}&path=notes").get_json()
    assert listing["entries"][0]["name"] == "plan.md" and listing["project"]["writable"] is True
    assert [c["id"] for c in client.get(f"/api/agent/chats?project={pid}").get_json()["chats"]] == [chat["id"]]
    # Undo removes the project file row too.
    change = client.get(f"/api/agent/changes?project={pid}").get_json()["changes"][0]
    assert client.post(f"/api/agent/changes/{change['id']}/revert", json={"project_id": pid}).status_code == 200
    assert "plan.md" not in _project_files(pid)
    # Opening the .mxt resumes the same chat.
    response = client.get(f"/agent/transcript/{files[mxt[0]]['id']}")
    assert response.status_code == 302 and f"chat={chat['id']}" in response.headers["Location"]


def test_project_viewer_is_read_only_and_outsiders_blocked(project):
    client, ids, login, pid = project
    with app.app_context():
        db = get_db()
        db.execute("INSERT INTO project_assignments (project_id, user_id, role) VALUES (%s, %s, %s)",
                   (pid, ids["cosci"], "Project Viewer"))
        db.commit()
    login("cosci")
    projects = client.get("/api/agent/projects").get_json()["projects"]
    assert [(p["id"], p["writable"]) for p in projects] == [(pid, False)]
    status, data = _tool_project(client, "ws_write", {"path": "x.txt", "content": "x"}, pid)
    assert status == 400 and "read-only" in data["message"]
    # Removing the assignment removes access.
    with app.app_context():
        db = get_db()
        db.execute("DELETE FROM project_assignments WHERE user_id = %s", (ids["cosci"],))
        db.commit()
    assert client.post("/api/agent/chats", json={"project_id": pid}).status_code == 403
    assert client.get(f"/api/agent/workspace?project={pid}").status_code == 400


def _tool_project(client, name, arguments, pid):
    response = client.post(f"/api/agent/tools/{name}/run",
                           json={"arguments": arguments, "context": {}, "project_id": pid})
    return response.status_code, response.get_json()


def test_database_import_into_project(project, monkeypatch):
    client, _, _, pid = project
    import phonos_app.routes.api_databases as api_databases

    class FakeManager:
        def get_available_databases(self):
            return [{"id": "pdb", "name": "RCSB PDB", "description": "Structures"}]

        def get_connector(self, database):
            return object() if database == "pdb" else None

        def search_page(self, database, query, limit=10, offset=0, filters=None):
            return {"database": database, "query": query, "results": [{"id": "1CRN", "title": "Crambin"}],
                    "total": 1, "has_more": False, "suggestions": []}

        def fetch_file(self, database, identifier, file_format=None):
            return b"HEADER CRAMBIN\nEND\n", f"{identifier}.pdb"

    monkeypatch.setattr(api_databases, "get_db_manager", lambda: FakeManager())
    status, data = _tool_project(client, "database_search", {"database": "pdb", "query": "crambin"}, pid)
    assert status == 200 and data["result"]["results"][0]["id"] == "1CRN"
    status, data = _tool_project(client, "database_import", {"database": "pdb", "identifier": "1CRN"}, pid)
    assert status == 200, data
    files = _project_files(pid)
    assert "1CRN.pdb" in files and "database-imports" in files["1CRN.pdb"]["path"]
    status, data = _tool_project(client, "database_import", {"database": "pdb", "identifiers": ["2CRN", "3CRN"]}, pid)
    assert status == 200 and len(data["result"]["imported"]) == 2
    assert {"2CRN.pdb", "3CRN.pdb"} <= set(_project_files(pid))
    status, data = _tool(client, "database_import", {"database": "pdb", "identifier": "1CRN"})
    assert status == 400 and "project" in data["message"]


def test_worker_sandbox_policy_from_open_to_run(cowork, monkeypatch):
    from phonos_app.agent import shell_exec
    from phonos_app.helpers import sandbox_container

    client, ids, login = cowork
    warmed, ran = [], []
    monkeypatch.setattr(shell_exec.cm, "status", lambda: {"available": True})
    monkeypatch.setattr(sandbox_container, "warm", lambda uid, **kw: warmed.append((uid, kw)))
    monkeypatch.setattr(shell_exec, "run", lambda db, **kw: ran.append(kw) or {"exit_code": 0, "output": "42"})
    client.put("/api/agent/settings", json={"exec_backend": "shell", "sandbox_network": True,
                                           "sandbox_users_network": False, "sandbox_users": True})
    login("cosci")
    config = client.get("/api/agent/config").get_json()
    assert config["execution"]["available"] and not config["shell"]["available"]
    assert config["execution"]["exec_backend"] == "sandbox"
    _chat(client)
    assert warmed and warmed[-1][0] == ids["cosci"] and not warmed[-1][1]["network"]
    status, data = _tool(client, "run_command", {"command": "echo 42"})
    assert status == 200 and data["result"]["output"] == "42"
    assert ran[-1]["backend"] == "sandbox" and not ran[-1]["network"]
    login("coadmin")
    client.put("/api/agent/settings", json={"sandbox_users": False})
    login("cosci")
    assert not client.get("/api/agent/config").get_json()["execution"]["available"]
    assert _tool(client, "run_command", {"command": "echo 42"})[0] == 400
    assert len(ran) == 1
