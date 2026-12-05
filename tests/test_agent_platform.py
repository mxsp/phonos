"""Copilot harness, artifacts, knowledge graph, workflows and connections."""
from __future__ import annotations

import json
import os
import tempfile

import pytest

os.environ.setdefault("ENABLE_COPILOT", "true")

from production.database import init_db  # noqa: E402
from production.main import app  # noqa: E402
from phonos_app.helpers.database import get_db  # noqa: E402
from phonos_app.agent import harness  # noqa: E402


# ---------------------------------------------------------------------------
# harness (pure functions)
# ---------------------------------------------------------------------------
def test_repair_arguments_recovers_common_model_mistakes():
    assert harness.repair_arguments('{"a": 1}') == ({"a": 1}, "")
    assert harness.repair_arguments("") == ({}, "")
    value, note = harness.repair_arguments('```json\n{"a": 1,}\n```')
    assert value == {"a": 1} and note
    value, note = harness.repair_arguments("{'a': True, 'b': None}")
    assert value == {"a": True, "b": None} and "Python" in note
    value, note = harness.repair_arguments('{"query": "kinase", "limit": 5')
    assert value == {"query": "kinase", "limit": 5} and "truncated" in note
    value, note = harness.repair_arguments("not json at all")
    assert value is None and note
    assert harness.repair_arguments("[1, 2]")[0] is None


def test_validate_arguments_coerces_and_reports():
    schema = {"type": "object", "required": ["q"], "properties": {
        "q": {"type": "string"}, "limit": {"type": "integer"}, "flag": {"type": "boolean"},
        "ids": {"type": "array", "items": {"type": "integer"}},
        "mode": {"type": "string", "enum": ["fast", "slow"]},
    }}
    out, errors = harness.validate_arguments(schema, {"q": 5, "limit": "7", "flag": "yes", "ids": "[1, \"2\"]",
                                                      "mode": "FAST"})
    assert errors == []
    assert out == {"q": "5", "limit": 7, "flag": True, "ids": [1, 2], "mode": "fast"}
    _, errors = harness.validate_arguments(schema, {"limit": "many", "mode": "medium"})
    assert any('"q" is required' in e for e in errors)
    assert any('"limit"' in e for e in errors)
    assert any('"mode"' in e for e in errors)
    _, errors = harness.validate_arguments(schema, {}, check_required=False)
    assert errors == []


def test_suggest_loop_guard_and_compaction():
    assert "list_jobs" in harness.suggest_tools("list_job", ["list_jobs", "get_job", "list_files"])
    guard = harness.LoopGuard(3)
    assert not guard.hit("x", {"a": 1})
    assert not guard.hit("x", {"a": 1})
    assert guard.hit("x", {"a": 1})
    assert not guard.hit("x", {"a": 2})

    history = []
    for i in range(6):
        history += [{"role": "user", "content": f"q{i}" * 50},
                    {"role": "assistant", "content": "", "tool_calls": [{"id": f"c{i}"}]},
                    {"role": "tool", "tool_call_id": f"c{i}", "content": "r" * 400},
                    {"role": "assistant", "content": "a" * 100}]
    compacted, dropped = harness.compact_history(history, 1500)
    assert dropped > 0
    assert compacted[0]["role"] == "user"
    ids = {m.get("tool_call_id") for m in compacted if m["role"] == "tool"}
    calls = {c["id"] for m in compacted for c in (m.get("tool_calls") or [])}
    assert ids == calls  # pairs stay intact
    assert harness.compact_history(history, 10 ** 9) == (history, 0)


# ---------------------------------------------------------------------------
# app fixture
# ---------------------------------------------------------------------------
@pytest.fixture()
def env(monkeypatch, tmp_path):
    monkeypatch.setitem(app.config, "ENABLE_COPILOT_ENV", True)
    monkeypatch.setenv("PHONOS_DATA_DIR", str(tmp_path / "data"))
    for name in ("PHONOS_NEO4J_URL", "PHONOS_NEO4J_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    app.config.update(TESTING=True, DATABASE_FILE=path, DATABASE_URL="sqlite:///" + path)
    from phonos_app.agent import db as agent_db

    agent_db._READY.clear()
    with app.app_context():
        init_db()
        db = get_db()
        for name, admin in (("padmin", 1), ("psci", 0)):
            db.execute(
                "INSERT INTO users (user_id, username, plan, credits, is_admin, storage_quota, storage_used) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (name, name, "free", 100, admin, 10_000_000, 0),
            )
        db.commit()
        ids = {row["username"]: row["id"] for row in db.execute("SELECT id, username FROM users").fetchall()}
        db.execute("INSERT INTO projects (name, description, creator_id) VALUES (%s, %s, %s)",
                   ("Kinase screen", "demo", ids["padmin"]))
        db.commit()
        pid = db.execute("SELECT id FROM projects WHERE name = %s", ("Kinase screen",)).fetchone()["id"]
        db.execute("INSERT INTO jobs (job_id, project_id, name, model, status, creator_id) "
                   "VALUES (%s, %s, %s, %s, %s, %s)", ("job-aaa", pid, "Fold A", "esmfold", "completed", ids["padmin"]))
        db.execute("INSERT INTO jobs (job_id, project_id, name, model, status, creator_id) "
                   "VALUES (%s, %s, %s, %s, %s, %s)", ("job-bbb", pid, "Dock B", "diffdock", "queued", ids["padmin"]))
        db.commit()
    client = app.test_client()

    def login(name: str):
        with client.session_transaction() as session:
            session.clear()
            session["user_id"] = ids[name]
            session["username"] = name
            session["is_admin"] = name == "padmin"

    login("padmin")
    yield client, ids, login, pid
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


def _script(steps):
    calls = {"n": 0, "messages": []}

    def fake_stream(**kwargs):
        calls["messages"].append(kwargs.get("messages"))
        index = min(calls["n"], len(steps) - 1)
        calls["n"] += 1
        step = steps[index]
        if isinstance(step, str):
            yield {"type": "text", "text": step}
            yield {"type": "done", "tool_calls": [], "usage": {"prompt_tokens": 3, "completion_tokens": 2}}
        else:
            yield {"type": "done", "tool_calls": [
                {"id": f"c{index}_{i}", "type": "function",
                 "function": {"name": name, "arguments": args if isinstance(args, str) else json.dumps(args)}}
                for i, (name, args) in enumerate(step)
            ], "usage": {"prompt_tokens": 5, "completion_tokens": 1}}

    fake_stream.calls = calls
    return fake_stream


def _run_turn(client, monkeypatch, steps, *, project_id=None):
    from phonos_app.agent import runner, settings as agent_settings

    fake = _script(steps)
    monkeypatch.setattr(runner, "stream_completion", fake)
    monkeypatch.setattr(agent_settings, "read_settings", lambda db: {
        **agent_settings.DEFAULTS, "model": "fake-model", "api_key_set": True, "web_enabled": False,
        "shell_enabled": False, "enabled": True, "permission_default": "ask",
    })
    body = {"project_id": project_id} if project_id else {}
    chat_id = client.post("/api/agent/chats", json=body).get_json()["chat"]["id"]
    response = client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": "go", "context": {}})
    return chat_id, _events(response.get_data(as_text=True)), fake


# ---------------------------------------------------------------------------
# catalog / execute_tool
# ---------------------------------------------------------------------------
def test_catalog_has_new_tools(env):
    from phonos_app.agent.tools import TOOL_SPECS, TOOLS

    assert len(TOOLS) == len(TOOL_SPECS)
    for name in ("create_artifact", "update_artifact", "graph_upsert", "graph_query", "graph_import_project",
                 "graph_cypher", "workflow_status", "platform_status", "list_containers", "container_logs"):
        assert name in TOOLS
    assert TOOLS["graph_delete"].approval is True
    assert TOOLS["list_containers"].admin_only is True
    assert TOOLS["graph_cypher"].admin_only is True


def test_execute_tool_suggests_and_validates(env):
    client, *_ = env
    status, data = _tool(client, "list_job", {})
    assert status in (400, 404)
    status, data = _tool(client, "graph_query", {"mode": "sideways"})
    assert status == 400 and "mode" in data["message"]


# ---------------------------------------------------------------------------
# artifacts
# ---------------------------------------------------------------------------
def test_artifact_lifecycle_and_routes(env):
    client, ids, login, pid = env
    status, data = _tool(client, "create_artifact", {"kind": "csv", "title": "Hits table",
                                                     "content": "name,score\nA,1\nB,2\n"})
    assert status == 200, data
    uid = data["result"]["artifact"]["uid"]
    assert "_artifact_event" not in json.dumps(data)
    status, data = _tool(client, "update_artifact", {"uid": uid, "find": "B,2", "replace": "B,3"})
    assert status == 200 and data["result"]["artifact"]["version"] == 2
    status, data = _tool(client, "read_artifact", {"uid": uid, "version": 1})
    assert "B,2" in data["result"]["content"]
    detail = client.get(f"/api/agent/artifacts/{uid}").get_json()["artifact"]
    assert detail["version"] == 2 and [v["version"] for v in detail["versions"]] == [1, 2]
    download = client.get(f"/api/agent/artifacts/{uid}?download=1&version=1")
    assert download.status_code == 200 and b"B,2" in download.data
    assert "sandbox" in download.headers["Content-Security-Policy"]
    assert "attachment" in download.headers["Content-Disposition"]

    status, data = _tool(client, "create_artifact", {"kind": "html", "title": "Page",
                                                     "content": "<h1>x</h1><script>alert(1)</script>"})
    html_uid = data["result"]["artifact"]["uid"]
    raw = client.get(f"/api/agent/artifacts/{html_uid}/raw")
    assert raw.mimetype == "text/html" and raw.headers["Content-Security-Policy"].startswith("sandbox")

    saved = client.post(f"/api/agent/artifacts/{uid}/save", json={})
    assert saved.status_code == 200, saved.get_json()
    assert saved.get_json()["path"] == "artifacts/Hits-table.csv"

    # Another user cannot read it.
    login("psci")
    assert client.get(f"/api/agent/artifacts/{uid}").status_code == 404
    login("padmin")
    assert client.delete(f"/api/agent/artifacts/{uid}").status_code == 200
    assert client.get(f"/api/agent/artifacts/{uid}").status_code == 404

    status, data = _tool(client, "create_artifact", {"kind": "spreadsheet", "title": "x", "content": "1"})
    assert status == 400 and "Unknown artifact kind" in data["message"]


def test_runner_streams_artifact_event_and_harness_errors(env, monkeypatch):
    client, *_ = env
    steps = [
        [("create_artifact", {"kind": "markdown", "title": "Report", "content": "# Result\nok"})],
        [("graph_query", '{"mode": "stats",}')],            # malformed JSON -> repaired
        [("no_such_tool", {})],                                # unknown tool -> suggestion error
        [("calculate", {"expression": "1+1"})],
        [("calculate", {"expression": "1+1"})],
        [("calculate", {"expression": "1+1"})],                # third identical call -> loop guard
        "Done.",
    ]
    chat_id, events, fake = _run_turn(client, monkeypatch, steps)
    kinds = [e["type"] for e in events]
    art = next(e for e in events if e["type"] == "artifact")
    assert art["title"] == "Report" and art["content"].startswith("# Result") and art["action"] == "created"
    results = [e for e in events if e["type"] == "tool_result"]
    assert all("duration_ms" in r for r in results)
    by_name = {}
    for r in results:
        by_name.setdefault(r["name"], []).append(r)
    assert by_name["graph_query"][0]["ok"] is True
    assert by_name["no_such_tool"][0]["ok"] is False
    assert by_name["calculate"][2]["ok"] is False and "already called" in by_name["calculate"][2]["summary"]
    done = events[-1]
    assert done["type"] == "done" and done["stats"]["tool_calls"] == 6 and done["stats"]["tool_errors"] == 2
    assert "artifact" in kinds
    listed = client.get(f"/api/agent/chats/{chat_id}/artifacts").get_json()["artifacts"]
    assert [a["title"] for a in listed] == ["Report"]
    # The system prompt tells the model about artifacts and the graph.
    system = fake.calls["messages"][0][0]["content"]
    assert "create_artifact" in system and "graph_upsert" in system


def test_runner_rejects_invalid_arguments_before_running(env, monkeypatch):
    client, *_ = env
    steps = [[("create_artifact", {"kind": "csv"})], "ok"]
    _, events, fake = _run_turn(client, monkeypatch, steps)
    result = next(e for e in events if e["type"] == "tool_result")
    assert result["ok"] is False and "required" in result["summary"]
    # The model saw the error as a tool message.
    second = fake.calls["messages"][1]
    assert second[-1]["role"] == "tool" and "required" in second[-1]["content"]


# ---------------------------------------------------------------------------
# graph
# ---------------------------------------------------------------------------
def test_graph_upsert_query_path_and_import(env, monkeypatch):
    client, ids, login, pid = env
    status, data = _tool(client, "graph_upsert", {
        "project_id": pid,
        "nodes": [{"key": "protein:P00533", "label": "Protein", "name": "EGFR", "props": {"organism": "human"}},
                  {"key": "compound:CID176870", "label": "Compound", "name": "Erlotinib"}],
        "edges": [{"src": "compound:CID176870", "dst": "protein:P00533", "rel": "inhibits"},
                  {"src": "paper:PMID123", "dst": "compound:CID176870", "rel": "DESCRIBES"}],
    })
    assert status == 200, data
    result = data["result"]
    assert result["nodes_created"] == 3 and result["edges_created"] == 2  # paper stub created
    status, data = _tool(client, "graph_query", {"project_id": pid, "mode": "neighbors", "key": "compound:CID176870"})
    keys = {n["key"] for n in data["result"]["nodes"]}
    assert keys == {"compound:CID176870", "protein:P00533", "paper:PMID123"}
    status, data = _tool(client, "graph_query", {"project_id": pid, "mode": "path", "key": "paper:PMID123",
                                                 "target": "protein:P00533"})
    assert data["result"]["found"] and data["result"]["length"] == 2
    assert data["result"]["edges"][1]["rel"] == "INHIBITS"
    status, data = _tool(client, "graph_query", {"project_id": pid, "text": "erlo"})
    assert [n["name"] for n in data["result"]["nodes"]] == ["Erlotinib"]
    # Update merges props.
    _tool(client, "graph_upsert", {"project_id": pid, "nodes": [{"key": "protein:P00533", "props": {"gene": "EGFR"}}]})
    status, data = _tool(client, "graph_query", {"project_id": pid, "mode": "node", "key": "protein:P00533"})
    assert data["result"]["node"]["props"] == {"organism": "human", "gene": "EGFR"}

    status, data = _tool(client, "graph_import_project", {"project_id": pid})
    assert status == 200 and data["result"]["jobs"] == 2 and data["result"]["models"] == 2
    snap = client.get(f"/api/agent/graph?project={pid}").get_json()
    assert snap["stats"]["labels"]["Job"] == 2
    assert any(e["rel"] == "RAN_ON" for e in snap["edges"])
    node = client.get(f"/api/agent/graph/node?project={pid}&key=project:{pid}").get_json()
    assert len(node["nodes"]) >= 3

    # Import twice is idempotent.
    status, data = _tool(client, "graph_import_project", {"project_id": pid})
    assert data["result"]["nodes_created"] == 0

    # Invalid keys are rejected with a usable message.
    status, data = _tool(client, "graph_upsert", {"project_id": pid, "nodes": [{"key": "no spaces allowed"}]})
    assert status == 400 and "Invalid node key" in data["message"]

    # A user without access cannot read the project graph.
    login("psci")
    assert client.get(f"/api/agent/graph?project={pid}").status_code == 400
    login("padmin")
    assert client.delete(f"/api/agent/graph?project={pid}", json={}).status_code == 400
    assert client.delete(f"/api/agent/graph?project={pid}", json={"confirm": True}).status_code == 200
    assert client.get(f"/api/agent/graph?project={pid}").get_json()["stats"]["nodes"] == 0


def test_graph_cypher_requires_neo4j_and_blocks_writes(env, monkeypatch):
    client, *_ = env
    status, data = _tool(client, "graph_cypher", {"query": "MATCH (n) RETURN n"})
    assert status == 400 and "Neo4j" in data["message"]
    from phonos_app.agent import graph

    with app.app_context():
        db = get_db()
        saved = graph.save_neo4j_config(db, 1, {"url": "http://127.0.0.1:7474", "user": "neo4j",
                                                "password": "s3cret-pass"})
        assert saved["password_set"] and "password" not in saved
        captured = {}

        def fake_run(db_, statement, parameters=None, *, write=False, timeout=15):
            captured.update(statement=statement, parameters=parameters, write=write)
            return {"columns": ["n"], "rows": [[1]]}

        monkeypatch.setattr(graph, "neo4j_run", fake_run)
        with pytest.raises(graph.GraphError):
            graph.cypher_read(db, "MATCH (n) DETACH DELETE n")
        with pytest.raises(graph.GraphError):
            graph.cypher_read(db, "MATCH (n) RETURN n; MATCH (m) RETURN m")
        result = graph.cypher_read(db, "MATCH (n:PhonosNode) RETURN n.name", {"scope": "user:1"})
        assert result["rows"] == [[1]] and captured["statement"].endswith("LIMIT 200") and not captured["write"]
        cfg = graph.neo4j_config(db, with_secret=True)
        assert cfg["password"] == "s3cret-pass"
    conn = client.get("/api/agent/connections").get_json()
    assert conn["graph"]["neo4j"]["enabled"] is True
    assert "s3cret" not in json.dumps(conn)


# ---------------------------------------------------------------------------
# workflows, connections, provider retry
# ---------------------------------------------------------------------------
def test_workflows_and_connections_routes(env):
    client, ids, login, pid = env
    data = client.get(f"/api/agent/workflows?project={pid}").get_json()
    assert data["status"] == "success" and data["jobs_by_status"] == {"completed": 1, "queued": 1}
    conn = client.get("/api/agent/connections").get_json()
    for key in ("llm", "graph", "docker", "shell", "providers"):
        assert key in conn
    assert all("api_key" not in json.dumps(p) or "has_key" in p for p in conn["providers"])
    status, data = _tool(client, "platform_status")
    assert status == 200 and "LLM" in data["result"]["summary"]
    login("psci")
    assert client.put("/api/agent/connections/graph", json={"url": "http://x:7474"}).status_code == 403


def test_provider_retry_backoff(monkeypatch):
    from phonos_app.agent import llm

    attempts = {"n": 0}

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def __iter__(self):
            yield b'data: {"choices":[{"delta":{"content":"hi"}}]}\n'
            yield b"data: [DONE]\n"

    def fake_post(info, payload, *, timeout, session_id):
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise llm.ProviderError("HTTP 429", 502, http_status=429, retryable=True, retry_after=0)
        return _Resp()

    monkeypatch.setattr(llm, "_post", fake_post)
    monkeypatch.setattr(llm, "provider_config", lambda db, profile_id=None: {"api_key": "k", "base_url": "http://x"})
    events = list(llm.stream_completion(db=None, model="m", messages=[]))
    assert attempts["n"] == 3
    assert [e["type"] for e in events] == ["retry", "retry", "text", "done"]

    attempts["n"] = 0

    def always_401(info, payload, *, timeout, session_id):
        attempts["n"] += 1
        raise llm.ProviderError("HTTP 401", 502, http_status=401, retryable=False)

    monkeypatch.setattr(llm, "_post", always_401)
    with pytest.raises(llm.ProviderError):
        list(llm.stream_completion(db=None, model="m", messages=[]))
    assert attempts["n"] == 1
