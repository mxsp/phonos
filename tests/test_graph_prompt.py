"""How the Copilot system prompt teaches the knowledge graph: playbook per pack, live graph state."""
from __future__ import annotations

from types import SimpleNamespace

from phonos_app.agent import harness
from phonos_app.helpers.database import get_db
from production.main import app

# Reuse the app/database fixture and tool helper of the Copilot platform tests.
from tests.test_agent_platform import _tool, env  # noqa: F401

PLAYBOOK = "## Knowledge graph (graph_* tools)"


def _rules(**kwargs) -> str:
    return harness.rules_block(web_enabled=False, shell_ready=False, mode="ask", **kwargs)


def test_playbook_follows_the_graph_pack():
    short, full = _rules(), _rules(graph_detail=True)
    assert PLAYBOOK not in short and PLAYBOOK in full
    # The short rule still carries the first moves; the playbook replaces it instead of repeating it.
    assert "Actively enrich it on the go with graph_upsert" in short
    assert "Actively enrich it on the go with graph_upsert" not in full
    for needle in ("Look before you write", "A key is the identity", "skipped", "never store a prediction as a "
                   "measurement", "graph_delete only when the user asks", "scope = $scope"):
        assert needle in full


def test_build_adds_the_playbook_when_the_graph_pack_is_loaded(env):
    client, ids, login, pid = env
    user = {"id": ids["padmin"], "username": "padmin", "is_admin": True, "plan": "free"}
    with app.app_context():
        db = get_db()

        def prompt(packs):
            return harness.build(db, user, {}, None, settings={}, packs_loaded=packs, max_steps=5)

        assert PLAYBOOK not in prompt({"research"})
        assert PLAYBOOK in prompt({"research", "graph"})
        assert PLAYBOOK in prompt(None)                         # tool_loading=all: every pack is offered
        assert "Knowledge graph (personal): 0 nodes, 0 edges." in prompt({"graph"})


def test_state_line_reports_counts_types_and_policy(env):
    client, ids, login, pid = env
    user = {"id": ids["padmin"], "is_admin": True}
    scope = SimpleNamespace(project_id=pid)
    with app.app_context():
        db = get_db()
        assert "Empty: graph_import_project" in harness.graph_state_block(db, user, scope)
        # A personal chat has no project to import, so it is not told to.
        assert "graph_import_project" not in harness.graph_state_block(db, user, None)

    assert _tool(client, "graph_import_project", {"project_id": pid})[0] == 200
    client.put(f"/api/agent/graph/policy?project={pid}", json={"ingest": {"labels_off": ["Paper"]},
                                                              "display": {"labels_off": ["File"]}})
    with app.app_context():
        line = harness.graph_state_block(get_db(), user, scope)
    assert "Knowledge graph (this project):" in line and "Empty" not in line
    assert "Job 2" in line and "HAS_JOB 2" in line and "Model 2" in line
    assert "Not stored (graph policy): Paper." in line          # the display filter is not a storage rule
    assert "Neo4j" not in line and line.endswith("\n") and "\n" not in line[:-1]


def test_state_line_mentions_neo4j_for_admins_only(env, monkeypatch):
    client, ids, login, pid = env
    monkeypatch.setenv("PHONOS_NEO4J_URL", "http://neo4j.invalid:7474")
    with app.app_context():
        db = get_db()
        assert "Neo4j is connected" in harness.graph_state_block(db, {"id": ids["padmin"], "is_admin": True}, None)
        assert "Neo4j" not in harness.graph_state_block(db, {"id": ids["psci"], "is_admin": False}, None)


def test_state_line_never_breaks_the_prompt():
    class Broken:
        def execute(self, *args, **kwargs):
            raise RuntimeError("database is down")

    assert harness.graph_state_block(Broken(), {"id": 1}, None) == ""
    assert harness.graph_state_block(None, {"id": 1}, None) == ""
    assert harness.graph_state_block(Broken(), {}, None) == ""
