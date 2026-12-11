"""Large knowledge graphs, chats in the project graph, and the light chat graph the browser polls."""

from __future__ import annotations

import os
import tempfile
import time

import pytest

os.environ.setdefault("ENABLE_COPILOT", "true")

from production.database import init_db  # noqa: E402
from production.main import app  # noqa: E402
from phonos_app.helpers.database import get_db  # noqa: E402
from phonos_app.agent import chat_graph_sync, graph, graph_policy, locks, session_graph, store  # noqa: E402

SCOPE = "project:7"


@pytest.fixture()
def env(monkeypatch, tmp_path):
    monkeypatch.setitem(app.config, "ENABLE_COPILOT_ENV", True)
    monkeypatch.setenv("PHONOS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(locks, "redis_client", lambda: None)
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    app.config.update(TESTING=True, DATABASE_FILE=path, DATABASE_URL="sqlite:///" + path)
    from phonos_app.agent import db as agent_db

    agent_db._READY.clear()
    with app.app_context():
        init_db()
        db = get_db()
        db.execute("INSERT INTO users (user_id, username, plan, credits, is_admin, storage_quota, storage_used) "
                   "VALUES (%s, %s, %s, %s, %s, %s, %s)", ("g", "g", "free", 100, 1, 10_000_000, 0))
        db.commit()
        uid = db.execute("SELECT id FROM users WHERE username = 'g'").fetchone()["id"]
        yield db, uid
    try:
        os.unlink(path)
    except OSError:
        pass


def _count(db, table):
    return db.execute(f"SELECT COUNT(*) AS n FROM {table} WHERE scope_key = %s", (SCOPE,)).fetchone()["n"]


# --------------------------------------------------------------------------- scale
def _fill(db, hubs=20, leaves=12_000):
    for start in range(0, leaves, 240):
        nodes, edges = [], []
        for i in range(start, min(start + 240, leaves)):
            nodes.append({"key": f"file:{i}", "label": "File", "name": f"f{i}"})
            edges.append({"src": f"protein:H{i % hubs}", "dst": f"file:{i}", "rel": "HAS"})
        graph.upsert(db, SCOPE, nodes, edges, mirror=False)


def test_large_graph_stays_quick_and_connected(env):
    db, _ = env
    _fill(db)
    assert graph.stats(db, SCOPE)["nodes"] == 12_020
    began = time.monotonic()
    snap = graph.snapshot(db, SCOPE, limit=2000)
    took = time.monotonic() - began
    assert took < 5, f"snapshot took {took:.1f}s"
    assert snap["truncated"] and snap["total"] == 12_020 and len(snap["nodes"]) == 2000
    shown = {n["key"]: n for n in snap["nodes"]}
    assert all(f"protein:H{i}" in shown for i in range(20)), "the hubs hold the picture together"
    assert shown["protein:H0"]["degree"] == 600
    # Every drawn file hangs on its hub: before, only the first 900 nodes got their edges.
    assert len(snap["edges"]) == 1980
    path = graph.shortest_path(db, SCOPE, "file:0", "file:20")
    assert path["found"] and path["length"] == 2
    assert not graph.shortest_path(db, SCOPE, "file:0", "file:1")["found"]


def test_small_graph_is_shown_whole(env):
    db, _ = env
    graph.upsert(db, SCOPE, [{"key": "paper:1", "label": "Paper", "props": {"abstract": "x" * 900, "year": 2020}}],
                 [{"src": "paper:1", "dst": "protein:P1", "rel": "DESCRIBES"}])
    snap = graph.snapshot(db, SCOPE)
    assert not snap["truncated"] and len(snap["nodes"]) == 2 and len(snap["edges"]) == 1
    paper = next(n for n in snap["nodes"] if n["key"] == "paper:1")
    assert paper["clipped"] and len(paper["props"]["abstract"]) < 300 and paper["props"]["year"] == 2020
    full = graph.neighborhood(db, SCOPE, "paper:1")
    assert len(next(n for n in full["nodes"] if n["key"] == "paper:1")["props"]["abstract"]) == 900


def test_rewriting_the_same_data_changes_nothing(env):
    db, _ = env
    nodes = [{"key": "protein:P1", "label": "Protein", "name": "One", "props": {"a": 1}}]
    edges = [{"src": "protein:P1", "dst": "gene:G1", "rel": "FROM", "confidence": 0.9, "evidence": "PMID:1"}]
    first = graph.upsert(db, SCOPE, nodes, edges)
    assert (first["nodes_created"], first["edges_created"]) == (2, 1)
    db.execute("UPDATE phonos_agent_graph_nodes SET updated_at = '2001-01-01 00:00:00' WHERE scope_key = %s", (SCOPE,))
    again = graph.upsert(db, SCOPE, nodes, edges)
    assert (again["nodes_created"], again["nodes_updated"], again["edges_updated"]) == (0, 1, 1)
    row = db.execute("SELECT updated_at FROM phonos_agent_graph_nodes WHERE node_key = 'protein:P1'").fetchone()
    assert str(row["updated_at"]).startswith("2001")
    graph.upsert(db, SCOPE, [{"key": "protein:P1", "label": "Protein", "name": "One", "props": {"b": 2}}],
                 [{"src": "protein:P1", "dst": "gene:G1", "rel": "FROM"}, {"src": "protein:P1", "dst": "gene:G1", "rel": "FROM"}])
    assert graph.get_node(db, SCOPE, "protein:P1")["props"] == {"a": 1, "b": 2}
    edge = graph.neighborhood(db, SCOPE, "protein:P1")["edges"]
    assert len(edge) == 1 and edge[0]["evidence"] == "PMID:1" and edge[0]["confidence"] == 0.9


# --------------------------------------------------------------------------- chats
def _chat(db, uid, shared=True):
    db.execute("INSERT INTO projects (id, name) VALUES (7, 'P')") if not db.execute(
        "SELECT 1 FROM projects WHERE id = 7").fetchone() else None
    chat = store.create_chat(db, uid, title="EGFR work", model="m", project_id=7)
    if shared:
        store.set_prefs(db, uid, chat["id"], {"transcript": {"path": "/x.mxt", "file_id": 1, "name": "x.mxt"}})
    for index, prompt in enumerate(("Fold it", "Thanks"), 1):
        msg = store.add_message(db, chat["id"], "user", prompt)
        turn = session_graph.record_turn_start(db, chat, msg, None, turn_index=index)
        if index == 1:
            session_graph.record_tool_call(db, chat["id"], parent_key=turn["input_key"], call_id="c1", name="run_model",
                                           arguments={"model_id": "esmfold-re", "file_id": 12}, turn_index=1)
            session_graph.record_tool_result(db, chat["id"], call_id="c1", name="run_model", arguments={"file_id": 12},
                                             result={"job_id": "abc123", "preview": "y" * 3000}, ok=True, turn_index=1)
            session_graph.record_tool_call(db, chat["id"], parent_key=turn["input_key"], call_id="c2",
                                           name="uniprot_search", arguments={"query": "EGFR"}, turn_index=1)
    return chat


def test_chat_lands_in_the_project_graph(env):
    db, uid = env
    chat = _chat(db, uid)
    graph.upsert(db, SCOPE, [{"key": "job:abc123", "label": "Job", "name": "My fold", "props": {"status": "done"}}], [])
    assert chat_graph_sync.sync_project(db, 7) == {"chats": 1}
    data = graph.snapshot(db, SCOPE)
    nodes = {n["key"]: n for n in data["nodes"]}
    links = {(e["src"], e["rel"], e["dst"]) for e in data["edges"]}
    chat_key = f"chat:{chat['id']}"
    question = next(k for k in nodes if k.startswith("question:"))
    assert nodes[chat_key]["name"] == "EGFR work" and nodes[chat_key]["props"]["questions"] == 2
    assert sum(k.startswith("question:") for k in nodes) == 1, "a question that touched nothing is not a node"
    assert {("project:7", "HAS_CHAT", chat_key), (chat_key, "ASKED", question), (question, "PRODUCED", "job:abc123"),
            (question, "USED", "file:12"), (question, "QUERIED", "database:uniprot")} <= links
    assert nodes["job:abc123"]["name"] == "My fold" and nodes["job:abc123"]["props"]["status"] == "done"

    before = _count(db, "phonos_agent_graph_nodes")
    chat_graph_sync.sync_project(db, 7)
    assert _count(db, "phonos_agent_graph_nodes") == before, "syncing twice adds nothing"
    chat_graph_sync.remove_chat(db, chat)
    left = {n["key"] for n in graph.snapshot(db, SCOPE)["nodes"]}
    assert chat_key not in left and question not in left and "job:abc123" in left


def test_unshared_chats_and_switched_off_source_stay_out(env):
    db, uid = env
    _chat(db, uid, shared=False)
    assert chat_graph_sync.sync_project(db, 7) == {"chats": 0}
    assert _count(db, "phonos_agent_graph_nodes") == 0
    _chat(db, uid)
    graph_policy.save(db, SCOPE, uid, {"ingest": {"sources_off": ["chat"], "labels_off": []}})
    chat_graph_sync.sync_project(db, 7)
    assert _count(db, "phonos_agent_graph_nodes") == 0


def test_drafts_and_workspace_files_are_not_project_entities():
    key = chat_graph_sync.project_key
    assert key("artifact:ws:notes/a.txt") == "" and key("artifact:plan:3") == "" and key("artifact:note:x") == ""
    assert key("artifact:job:type-9_tool:call_1") == "" and key("artifact:file:name.pdb") == ""
    assert key("artifact:job:ab12") == "job:ab12" and key("artifact:pdb:1l2y") == "structure:1L2Y"


# --------------------------------------------------------------------------- chat graph payload
def test_chat_graph_is_light_and_polls_are_cheap(env):
    db, uid = env
    chat = _chat(db, uid)
    client = app.test_client()
    with client.session_transaction() as session:
        session.update(user_id=uid, username="g", is_admin=True)
    url = f"/api/agent/chats/{chat['id']}/session-graph"
    full = client.get(url)
    light = client.get(url + "?lite=1")
    assert len(light.data) < len(full.data)
    data = light.get_json()
    tool = next(n for n in data["graph"]["nodes"] if n["node_key"] == "tool:c1")
    assert tool["data"]["partial"] is True and tool["data"]["tool_name"] == "run_model"
    again = client.get(f"{url}?lite=1&since={data['version']}").get_json()
    assert again["unchanged"] is True and "graph" not in again
    detail = client.get(f"{url}/nodes/tool:c1").get_json()["node"]
    assert len(str(detail["data"]["preview"])) > 2000 and "partial" not in detail["data"]
    session_graph.annotate_node(db, chat["id"], "tool:c1", user_note="hi")
    assert "graph" in client.get(f"{url}?lite=1&since={data['version']}").get_json()
    assert client.get(f"{url}/nodes/nope").status_code == 404
