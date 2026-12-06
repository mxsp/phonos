"""Selective graph: ingest policy (what is stored) and display filters (what is shown)."""
from __future__ import annotations

import pytest

from phonos_app.agent import graph_policy

# Reuse the app/database fixture and tool helper of the Copilot platform tests.
from tests.test_agent_platform import _tool, env  # noqa: F401




def test_clean_normalizes_and_rejects():
    policy = graph_policy.clean({"ingest": {"labels_off": ["paper", "Paper", "protein"], "sources_off": ["ENRICH"]},
                                 "display": {"rels_off": ["has file"]}})
    assert policy["ingest"]["labels_off"] == ["Paper", "Protein"]
    assert policy["ingest"]["sources_off"] == ["enrich"]
    assert policy["display"]["rels_off"] == ["HAS_FILE"]
    assert graph_policy.is_default(graph_policy.default_policy())
    with pytest.raises(graph_policy.PolicyError):
        graph_policy.clean({"ingest": {"labels_off": ["1x"]}})
    with pytest.raises(graph_policy.PolicyError):
        graph_policy.clean({"ingest": {"labels_off": "Paper"}})
    # Partial payloads merge over the base instead of resetting it.
    base = graph_policy.clean({"ingest": {"labels_off": ["Paper"]}})
    merged = graph_policy.clean({"display": {"labels_off": ["File"]}}, base)
    assert merged["ingest"]["labels_off"] == ["Paper"] and merged["display"]["labels_off"] == ["File"]


def _set_policy(client, pid, body):
    response = client.put(f"/api/agent/graph/policy?project={pid}", json=body)
    assert response.status_code == 200, response.get_json()
    return response.get_json()


def test_upsert_skips_disabled_labels_and_edges(env):
    client, ids, login, pid = env
    _set_policy(client, pid, {"ingest": {"labels_off": ["Paper"]}})
    status, data = _tool(client, "graph_upsert", {"project_id": pid, "nodes": [
        {"key": "protein:P00533", "label": "Protein", "name": "EGFR"},
        {"key": "paper:PMID1", "label": "Paper", "name": "A paper"},
    ], "edges": [
        {"src": "paper:PMID1", "dst": "protein:P00533", "rel": "DESCRIBES"},   # touches a disabled type
        {"src": "protein:P00533", "dst": "paper:PMID2", "rel": "CITED_BY"},    # the stub would be a Paper
        {"src": "protein:P00533", "dst": "gene:EGFR", "rel": "ENCODED_BY"},    # fine
    ]})
    assert status == 200, data
    result = data["result"]
    assert (result["nodes_created"], result["skipped_nodes"]) == (2, 1)        # EGFR + the gene stub
    assert (result["edges_created"], result["skipped_edges"]) == (1, 2)
    assert "policy turns off: Paper" in result["summary"]
    stats = client.get(f"/api/agent/graph?project={pid}").get_json()["stats"]
    assert stats["labels"] == {"Protein": 1, "Gene": 1}                        # no Paper stub leaked in
    status, data = _tool(client, "graph_query", {"project_id": pid, "mode": "node", "key": "paper:PMID2"})
    assert status == 400

    # An edge to an already stored node of a disabled type is dropped as well.
    _set_policy(client, pid, {"ingest": {"labels_off": []}})
    _tool(client, "graph_upsert", {"project_id": pid, "nodes": [{"key": "paper:PMID9", "label": "Paper"}]})
    _set_policy(client, pid, {"ingest": {"labels_off": ["Paper"]}})
    status, data = _tool(client, "graph_upsert", {"project_id": pid, "edges": [
        {"src": "protein:P00533", "dst": "paper:PMID9", "rel": "STUDIED_IN"}]})
    assert data["result"]["skipped_edges"] == 1 and data["result"]["edges_created"] == 0
    assert data["result"]["graph_changed"] is False          # nothing was stored, so no graph refresh


def test_disabled_source_blocks_the_whole_write(env):
    client, ids, login, pid = env
    _set_policy(client, pid, {"ingest": {"sources_off": ["phonos"]}})
    status, data = _tool(client, "graph_import_project", {"project_id": pid})
    assert status == 200, data
    assert data["result"]["nodes_created"] == 0 and data["result"]["skipped_nodes"] > 0
    assert client.get(f"/api/agent/graph?project={pid}").get_json()["stats"]["nodes"] == 0
    # Other writers (Copilot's own graph_upsert) are unaffected.
    _tool(client, "graph_upsert", {"project_id": pid, "nodes": [{"key": "protein:P1", "label": "Protein"}]})
    assert client.get(f"/api/agent/graph?project={pid}").get_json()["stats"]["nodes"] == 1


def test_importer_respects_label_policy_and_tools_report_it(env):
    client, ids, login, pid = env
    _set_policy(client, pid, {"ingest": {"labels_off": ["File", "Model"]}})
    status, data = _tool(client, "graph_import_project", {"project_id": pid})
    assert status == 200, data
    assert "policy turns off: File, Model" in data["result"]["summary"]
    snap = client.get(f"/api/agent/graph?project={pid}").get_json()
    assert set(snap["stats"]["labels"]) == {"Project", "Job"}
    assert not any(e["rel"] == "RAN_ON" for e in snap["edges"])
    status, data = _tool(client, "graph_query", {"project_id": pid, "mode": "policy"})
    assert data["result"]["policy"]["ingest"]["labels_off"] == ["File", "Model"]
    assert "File, Model" in data["result"]["summary"]


def test_graph_enrich_refuses_when_public_databases_are_off(env):
    client, ids, login, pid = env
    _set_policy(client, pid, {"ingest": {"sources_off": ["enrich"]}})
    status, data = _tool(client, "graph_enrich", {"project_id": pid, "keys": ["protein:P00533"]})
    assert status == 400 and "turned off" in data["message"]
    # A turned-off node type is skipped before any network request is made.
    _set_policy(client, pid, {"ingest": {"sources_off": [], "labels_off": ["Compound"]}})
    status, data = _tool(client, "graph_enrich", {"project_id": pid, "keys": ["compound:CID2244"]})
    assert status == 200 and data["result"]["skipped"][0]["reason"].startswith("Compound nodes are turned off")


def test_snapshot_filters_hide_without_deleting(env):
    client, ids, login, pid = env
    assert _tool(client, "graph_import_project", {"project_id": pid})[0] == 200
    full = client.get(f"/api/agent/graph?project={pid}").get_json()
    assert full["filtered"] is False and {"Job", "File", "Model", "Project"} >= set(full["stats"]["labels"])

    hidden = client.get(f"/api/agent/graph?project={pid}&hide_labels=Model,Job").get_json()
    assert hidden["filtered"] is True
    assert {n["label"] for n in hidden["nodes"]} == {"Project"}
    assert hidden["stats"] == full["stats"]                       # stats still describe the whole graph
    assert all(e["src"].startswith("project:") for e in hidden["edges"]) or not hidden["edges"]

    by_rel = client.get(f"/api/agent/graph?project={pid}&hide_rels=RAN_ON").get_json()
    assert by_rel["edges"] and not any(e["rel"] == "RAN_ON" for e in by_rel["edges"])
    by_source = client.get(f"/api/agent/graph?project={pid}&hide_sources=phonos").get_json()
    assert by_source["nodes"] == []
    assert client.get(f"/api/agent/graph?project={pid}&hide_labels=1x").status_code == 400
    assert client.get(f"/api/agent/graph?project={pid}").get_json()["filtered"] is False  # nothing was stored


def test_policy_routes_defaults_prune_and_permissions(env):
    client, ids, login, pid = env
    tool = _tool

    got = client.get(f"/api/agent/graph/policy?project={pid}").get_json()
    assert got["policy"] == graph_policy.default_policy()
    layer_ids = [layer["id"] for layer in got["catalog"]["layers"]]
    assert layer_ids[:4] == ["phonos", "proteins", "molecules", "literature"]
    assert {s["id"] for s in got["catalog"]["sources"]} >= {"phonos", "enrich", "copilot"}

    assert tool(client, "graph_import_project", {"project_id": pid})[0] == 200
    tool(client, "graph_upsert", {"project_id": pid, "nodes": [{"key": "paper:PMID1", "label": "Paper"}]})

    # Saving the policy never deletes anything by itself ...
    saved = client.put(f"/api/agent/graph/policy?project={pid}",
                       json={"ingest": {"labels_off": ["File", "Paper"]}, "display": {"rels_off": ["HAS_JOB"]}})
    assert saved.status_code == 200, saved.get_json()
    body = saved.get_json()
    assert body["pruned"] is None and body["policy"]["display"]["rels_off"] == ["HAS_JOB"]
    before = client.get(f"/api/agent/graph?project={pid}").get_json()
    assert "Paper" in before["stats"]["labels"]
    # ... and the saved display defaults apply when the request names no filter.
    assert before["filtered"] is True and not any(e["rel"] == "HAS_JOB" for e in before["edges"])
    assert before["display"]["rels_off"] == ["HAS_JOB"]

    # ... only an explicit prune does.
    pruned = client.put(f"/api/agent/graph/policy?project={pid}", json={"prune": True}).get_json()["pruned"]
    assert pruned["removed_nodes"] >= 1
    after = client.get(f"/api/agent/graph?project={pid}").get_json()
    assert "Paper" not in after["stats"]["labels"] and "File" not in after["stats"]["labels"]
    assert "Job" in after["stats"]["labels"]

    bad = client.put(f"/api/agent/graph/policy?project={pid}", json={"ingest": {"labels_off": "Paper"}})
    assert bad.status_code == 400

    login("psci")   # no access to the project: neither read nor write
    assert client.get(f"/api/agent/graph/policy?project={pid}").status_code == 400
    assert client.put(f"/api/agent/graph/policy?project={pid}", json={}).status_code == 400
    login("padmin")


def test_graph_routes_stay_available_when_copilot_is_off(env, monkeypatch):
    """The Project page's Graph tab must not depend on Copilot being switched on."""
    from production.main import app

    client, ids, login, pid = env
    monkeypatch.setitem(app.config, "ENABLE_COPILOT_ENV", False)
    login("psci")                                           # not an admin: the gate applies to them
    assert client.get("/api/agent/health").status_code == 404           # Copilot itself is hidden ...
    assert client.get("/api/agent/connections").status_code == 404
    snap = client.get("/api/agent/graph")                               # ... the graph is not
    assert snap.status_code == 200 and snap.get_json()["stats"]["nodes"] == 0
    assert client.get("/api/agent/graph/policy").status_code == 200
    saved = client.put("/api/agent/graph/policy", json={"display": {"labels_off": ["File"]}})
    assert saved.status_code == 200 and saved.get_json()["policy"]["display"]["labels_off"] == ["File"]
    # Project access rules still apply: this user cannot read the admin's project.
    assert client.get(f"/api/agent/graph?project={pid}").status_code == 400
    # Tools are Copilot's, so they stay behind the gate.
    assert client.post("/api/agent/tools/graph_query/run", json={"arguments": {"mode": "stats"}}).status_code == 404
    login("padmin")
