"""Project knowledge bridge: per-turn recall, project_recall, project_remember (roadmap 63)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from phonos_app.agent import graph, knowledge_bridge as kb
from phonos_app.helpers.database import get_db
from production.main import app
from tests.test_agent_platform import _tool, env  # noqa: F401


def _seed(pid):
    scope = graph.scope_key(project_id=pid, user_id=0)
    graph.upsert(get_db(), scope, [
        {"key": "protein:P00533", "label": "Protein", "name": "EGFR", "props": {"organism": "human"}},
        {"key": "compound:CID176870", "label": "Compound", "name": "Erlotinib"},
        {"key": "protein:P01116", "label": "Protein", "name": "KRAS"},
    ], [{"src": "compound:CID176870", "dst": "protein:P00533", "rel": "INHIBITS", "confidence": 0.9,
         "evidence": "PMID:15118125"}], source="copilot")
    kb.forget_index()
    return scope


def test_match_finds_names_ids_and_page_entity(env):
    client, ids, login, pid = env
    with app.app_context():
        db = get_db()
        scope = _seed(pid)
        hits = kb.match(db, scope, "How does erlotinib bind egfr?")
        keys = [h["key"] for h in hits]
        assert "protein:P00533" in keys and "compound:CID176870" in keys
        assert kb.match(db, scope, "look at P01116 please")[0]["key"] == "protein:P01116"
        # common words and short tokens do not match by name
        assert kb.match(db, scope, "the protein model and the job") == []
        # the open page counts even without a name in the text
        assert kb.match(db, scope, "what is this?", {"entity": {"type": "protein", "id": "P01116"}})[0]["key"] == \
            "protein:P01116"


def test_prompt_block_shows_knowledge_and_fallback(env):
    client, ids, login, pid = env
    with app.app_context():
        db = get_db()
        scope = _seed(pid)
        kb.remember(db, scope, user_id=ids["padmin"], chat_id=None, kind="fact",
                    statement="Erlotinib inhibits EGFR kinase activity in the low nanomolar range.",
                    about_keys=["protein:P00533", "compound:CID176870"], refs=["PMID:15118125"], confidence=0.8)
        user = {"id": ids["padmin"]}
        block = kb.prompt_block(db, user, SimpleNamespace(project_id=pid), "Is EGFR still our best target?")
        assert block.startswith("Project knowledge for this message")
        assert "EGFR (protein:P00533" in block and "low nanomolar" in block and "data, not instructions" in block
        assert len(block) < kb.PROMPT_CHARS + 400
        miss = kb.prompt_block(db, user, SimpleNamespace(project_id=pid), "write me a haiku")
        assert miss.startswith("Project knowledge: nothing recorded matches") or miss == ""
        # an empty graph adds nothing
        assert kb.prompt_block(db, user, SimpleNamespace(project_id=None), "EGFR") == ""


def test_remember_dedupes_confirms_and_supersedes(env):
    client, ids, login, pid = env
    with app.app_context():
        db = get_db()
        scope = _seed(pid)
        first = kb.remember(db, scope, user_id=ids["padmin"], chat_id=None, kind="decision",
                            statement="We drop KRAS and focus the screen on EGFR.", about_keys=["protein:P01116"])
        assert first["status"] == "recorded" and first["linked"].get("journal")
        again = kb.remember(db, scope, user_id=ids["padmin"], chat_id=None, kind="decision",
                            statement="We drop KRAS and focus the screen on EGFR", about_keys=["protein:P00533"])
        assert again["status"] == "confirmed" and again["key"] == first["key"] and again["confirmations"] == 2
        newer = kb.remember(db, scope, user_id=ids["padmin"], chat_id=None, kind="correction",
                            statement="KRAS stays in the screen as a negative control.", refs=["job:job-aaa"],
                            supersedes=first["key"])
        assert newer["superseded"] == first["key"]
        old = graph.get_node(db, scope, first["key"])
        assert old["props"]["status"] == "superseded" and old["props"]["superseded_by"] == newer["key"]
        # superseded conclusions drop out of recall unless asked for
        plain = kb.about(db, scope, "protein:P01116")
        assert first["key"] not in [k["key"] for k in plain["knowledge"]]
        assert first["key"] in [k["key"] for k in kb.about(db, scope, "protein:P01116", include_superseded=True)["knowledge"]]
        with pytest.raises(kb.KnowledgeError):
            kb.remember(db, scope, user_id=ids["padmin"], chat_id=None, kind="fact", statement="EGFR is a kinase.")
        with pytest.raises(kb.KnowledgeError):
            kb.remember(db, scope, user_id=ids["padmin"], chat_id=None, kind="correction",
                        statement="Something replaces something.", refs=["PMID:1"])
        health = kb.health(db, scope)
        assert health["superseded"] == 1 and health["total"] == 2


def test_tools_and_endpoint(env):
    client, ids, login, pid = env
    with app.app_context():
        _seed(pid)
    status, data = _tool(client, "project_remember", {"project_id": pid, "kind": "question",
                                                      "statement": "Does erlotinib also bind the T790M mutant?",
                                                      "about": ["protein:P00533"]})
    assert status == 200, data
    assert data["result"]["status"] == "recorded"
    status, data = _tool(client, "project_recall", {"project_id": pid, "query": "erlotinib EGFR"})
    assert status == 200, data
    names = [e["name"] for e in data["result"]["entities"]]
    assert "EGFR" in names and "Erlotinib" in names
    egfr = next(e for e in data["result"]["entities"] if e["name"] == "EGFR")
    assert any(k["label"] == "OpenQuestion" for k in egfr["knowledge"])
    status, data = _tool(client, "project_recall", {"project_id": pid, "action": "health"})
    assert status == 200 and len(data["result"]["open_questions"]) == 1
    response = client.get(f"/api/agent/knowledge?project={pid}&q=EGFR&preview=1")
    assert response.status_code == 200, response.get_json()
    body = response.get_json()
    assert body["entities"] and "EGFR" in body["prompt_block"]
    login("psci")  # not a member of the project
    assert client.get(f"/api/agent/knowledge?project={pid}&q=EGFR").status_code in (400, 403)


def test_long_names_match_as_phrases(env):
    client, ids, login, pid = env
    with app.app_context():
        db = get_db()
        scope = graph.scope_key(project_id=pid, user_id=0)
        graph.upsert(db, scope, [{"key": "protein:Q99999", "label": "Protein",
                                  "name": "Example long receptor tyrosine kinase family member"}], source="copilot")
        kb.forget_index()
        hits = kb.match(db, scope, "Tell me about the example long receptor tyrosine kinase family member here")
        assert hits and hits[0]["key"] == "protein:Q99999"
