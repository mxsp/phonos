"""Comprehensive tests for Phase 4 (Biological Data Workbenches) and Phase 5 (Pandora Intelligence)."""
import os
from types import SimpleNamespace

import pytest

os.environ["ENABLE_COPILOT"] = "true"
from production.main import app
from production.database import init_db
from phonos_app.helpers.database import get_db
from phonos_app.helpers import workbenches, intelligence
from phonos_app.agent.tools import ToolContext, ToolError, execute_tool, TOOLS, packs_for_turn, schemas_for
from phonos_app.agent.boundary import hidden_tools
from phonos_app.agent.autonomy import Autonomy, approval_reason

WB_URL = "/api/projects/1/workbenches"
INTEL_URL = "/api/projects/1/intelligence"
RESEARCH_URL = "/api/projects/1/research"


@pytest.fixture
def client(tmp_path, monkeypatch):
    path = str(tmp_path / "phase45.db")
    for key, value in dict(TESTING=True, DATABASE_FILE=path, DATABASE_URL="sqlite:///" + path).items():
        monkeypatch.setitem(app.config, key, value)
    with app.app_context():
        init_db()
        db = get_db()
        for uid, role in [(1, "Project Manager"), (2, "Project Viewer"), (3, "Project Contributor")]:
            db.execute(
                "INSERT INTO users (id,user_id,username,is_admin) VALUES (%s,%s,%s,0)",
                (uid, f"u{uid}", f"user{uid}"),
            )
            db.execute("INSERT INTO projects (id,name,creator_id) VALUES (%s,%s,%s)", (uid, f"P{uid}", uid))
            db.execute("INSERT INTO project_assignments (project_id,user_id,role) VALUES (1,%s,%s)", (uid, role))
            db.execute(
                "INSERT INTO files (id,project_id,creator_id,name,path) VALUES (%s,%s,%s,'assay.csv',%s)",
                (uid, uid, uid, f"/tmp/assay_{uid}.csv"),
            )
        db.commit()
    c = app.test_client()
    with c.session_transaction() as s:
        s["user_id"] = 1
    yield c


def test_phase4_all_9_workbenches_rbac_revisions_and_encryption(client):
    res = client.get(WB_URL)
    assert res.status_code == 200
    assert set(res.json["catalog"].keys()) == {
        "microscopy",
        "genomics",
        "transcriptomics",
        "proteomics",
        "metabolomics",
        "flow_cytometry",
        "pathology",
        "chemistry",
        "ecology",
    }
    assert res.json["writable"] is True

    # Create encrypted revisioned workbench record linked to project file:1
    payload = {
        "workbench": "transcriptomics",
        "title": "IFN-alpha RNA-seq",
        "state": "Active",
        "notes": "Welch DE analysis across 3 replicates",
        "links": ["file:1"],
        "payload": {
            "rows": [
                {"gene": "IFIT1", "log2FC": 3.8, "pvalue": 0.0004},
                {"gene": "MYC", "log2FC": -1.9, "pvalue": 0.008},
                {"gene": "GAPDH", "log2FC": 0.05, "pvalue": 0.82},
            ],
            "metadata": {"log2fc_threshold": 1.0, "pvalue_threshold": 0.05},
        },
    }
    created = client.post(WB_URL, json=payload)
    assert created.status_code == 201, created.data
    rec = created.json["record"]
    assert rec["metrics"]["upregulated"] == 1
    assert rec["metrics"]["downregulated"] == 1
    assert rec["revision"] == 1

    # Optimistic concurrency revision update + 409 conflict
    ref = f"{WB_URL}/{rec['id']}"
    upd = client.put(ref, json=dict(payload, revision=1, state="Reviewed"))
    assert upd.status_code == 200
    assert upd.json["record"]["revision"] == 2
    assert client.put(ref, json=dict(payload, revision=1, state="Archived")).status_code == 409

    # Payload retrieval and at-rest encryption check
    got_payload = client.get(ref + "/payload")
    assert got_payload.status_code == 200
    assert len(got_payload.json["payload"]["rows"]) == 3
    with app.app_context():
        raw_row = get_db().execute("SELECT details, payload FROM workbench_records LIMIT 1").fetchone()
        assert b"IFN-alpha" not in bytes(raw_row["details"])
        assert b"IFIT1" not in bytes(raw_row["payload"])

    # Cross-project link rejection & Viewer read-only enforcement
    assert client.post(WB_URL, json=dict(payload, links=["file:2"])).status_code == 400
    assert client.get("/api/projects/2/workbenches").status_code == 403
    with client.session_transaction() as s:
        s["user_id"] = 2
    assert client.get(WB_URL).json["writable"] is False
    assert client.post(WB_URL, json=payload).status_code == 403


def test_phase4_chemistry_descriptors_and_domain_summaries(client):
    res = client.post("/api/workbenches/chemistry/descriptors", json={"smiles": "CC(=O)Oc1ccccc1C(=O)O"})
    assert res.status_code == 200
    desc = res.json["descriptor"]
    assert desc["lipinski_pass"] is True
    assert 170 <= desc["mw"] <= 190

    eco = workbenches.summarize_workbench_payload(
        "ecology",
        {"rows": [{"species": "A", "count": 10}, {"species": "B", "count": 10}]},
    )
    assert eco["species_richness"] == 2
    assert eco["shannon_index"] > 0.69
    assert eco["simpson_diversity"] == 0.5


def test_phase5_memory_claims_contradictions_stats_qa_repro_report_and_activity(client):
    # Seed sample, two experiments, and two saved analyses (one with formula error & outliers)
    s1 = client.post(RESEARCH_URL, json={"kind": "sample", "title": "HeLa-WT", "label": "Box A1", "links": ["file:1"]}).json["record"]
    e1 = client.post(
        RESEARCH_URL,
        json={"kind": "experiment", "title": "Dose Screen A", "notes": "10 uM treatment protocol", "links": [f"sample:{s1['id']}"]},
    ).json["record"]
    e2 = client.post(
        RESEARCH_URL,
        json={"kind": "experiment", "title": "Dose Screen B", "notes": "50 uM treatment protocol", "links": [f"sample:{s1['id']}"]},
    ).json["record"]
    a1 = client.post(
        RESEARCH_URL,
        json={
            "kind": "analysis",
            "title": "Assay A Values",
            "notes": "Normalized fluorescence readouts",
            "links": [f"experiment:{e1['id']}"],
            "worksheet": {
                "columns": ["Dose", "Signal", "Group"],
                "raw": [
                    ["1", "10.2", "Ctrl"],
                    ["2", "10.8", "Ctrl"],
                    ["3", "11.0", "Ctrl"],
                    ["4", "24.5", "Treat"],
                    ["5", "25.1", "Treat"],
                    ["6", "26.0", "Treat"],
                ],
            },
        },
    ).json["record"]
    a2 = client.post(
        RESEARCH_URL,
        json={
            "kind": "analysis",
            "title": "Assay B Noisy",
            "notes": "",
            "links": [f"experiment:{e2['id']}"],
            "worksheet": {
                "columns": ["Signal"],
                "raw": [["12"], ["13"], ["12"], ["12"], ["13"], ["999"], ["#DIV/0!"]],
            },
        },
    ).json["record"]

    # Update sample after analysis to trigger stale-revision detection
    client.put(f"{RESEARCH_URL}/{s1['id']}", json={"kind": "sample", "title": "HeLa-WT", "state": "Used", "revision": 1})

    # Persistent scientific memory + contradicting claims
    c_sup = client.post(
        f"{INTEL_URL}/memory",
        json={
            "kind": "claim",
            "title": "Compound X activates STAT1 phosphorylation",
            "claim": "Compound X activates STAT1 phosphorylation",
            "stance": "supports",
            "confidence": 0.9,
            "content": "Strong increase observed in Assay A.",
            "links": [f"analysis:{a1['id']}"],
        },
    )
    assert c_sup.status_code == 201
    c_ref = client.post(
        f"{INTEL_URL}/memory",
        json={
            "kind": "claim",
            "title": "Compound X activates STAT1 phosphorylation",
            "claim": "Compound X activates STAT1 phosphorylation",
            "stance": "refutes",
            "confidence": 0.7,
            "content": "No activation observed in repeat Assay B.",
            "links": [f"analysis:{a2['id']}"],
        },
    )
    assert c_ref.status_code == 201

    # Statistical assistant: Welch t-test & correlation
    tt = client.post(
        f"{INTEL_URL}/stats",
        json={"record_id": a1["id"], "test_type": "ttest", "column": "Signal", "group_column": "Group"},
    )
    assert tt.status_code == 200
    assert tt.json["result"]["significant_0_05"] is True
    assert abs(tt.json["result"]["cohens_d"]) > 2.0

    corr = client.post(
        f"{INTEL_URL}/stats",
        json={"record_id": a1["id"], "test_type": "correlation", "column": "Dose", "second_column": "Signal"},
    )
    assert corr.status_code == 200
    assert corr.json["result"]["pearson_r"] > 0.85

    # Cross-experiment comparison
    cmp_res = client.post(f"{INTEL_URL}/compare", json={"record_ids": [e1["id"], e2["id"]]})
    assert cmp_res.status_code == 200
    assert f"sample:{s1['id']}" in cmp_res.json["shared_links"]

    # Automatic SVG chart generation
    chart_res = client.post(f"{INTEL_URL}/chart", json={"record_id": a1["id"], "chart_type": "line", "x_column": "Dose", "y_column": "Signal"})
    assert chart_res.status_code == 200
    assert "<svg" in chart_res.json["svg"]

    # Audit: data quality, contradictions, reproducibility
    audit = client.get(f"{INTEL_URL}/audit").json
    codes = {i["code"] for i in audit["quality"]["issues"]}
    assert "formula_errors" in codes
    assert "outliers" in codes
    assert audit["contradictions"]["contradiction_count"] >= 1
    assert 0 <= audit["reproducibility"]["reproducibility_score"] <= 100

    # Research report + unified activity history
    rep = client.post(f"{INTEL_URL}/report", json={"title": "Quarterly Summary"})
    assert rep.status_code == 200
    assert "# Quarterly Summary" in rep.json["markdown"]
    assert "Contradictions" in rep.json["markdown"]

    act = client.get(f"{INTEL_URL}/activity").json["events"]
    categories = {e["category"] for e in act}
    assert {"registry", "claim", "intelligence"} <= categories


def test_phase4_5_pandora_tools_boundary_and_approvals(client):
    assert approval_reason(Autonomy(level="smart"), TOOLS["workbench_save"], {}, None)
    assert approval_reason(Autonomy(level="smart"), TOOLS["memory_save"], {}, None)
    assert not approval_reason(Autonomy(level="auto"), TOOLS["memory_save"], {}, None)

    assert "workbenches" in packs_for_turn("Inspect my flow cytometry FCS gates")
    assert "journal" in packs_for_turn("Check contradictions and reproducibility in this project")
    assert "workbenches" in packs_for_turn("Summarize this", {"route": "workbenches", "workbench": {"id": "genomics"}})

    # Scope visibility checks
    def offered(scope, pack):
        return {s["function"]["name"] for s in schemas_for(packs={pack}, exclude=hidden_tools(scope))}

    assert "workbench_list" not in offered(None, "workbenches")
    assert "memory_search" not in offered(None, "journal")
    assert "workbench_save" not in offered(SimpleNamespace(writable=False), "workbenches")
    assert "memory_save" not in offered(SimpleNamespace(writable=False), "journal")
    assert "workbench_save" in offered(SimpleNamespace(writable=True), "workbenches")
    assert "memory_save" in offered(SimpleNamespace(writable=True), "journal")

    with app.app_context():
        db = get_db()
        # Personal chat cannot write
        personal_ctx = ToolContext(db, 3, extras={"personal_chat": True})
        with pytest.raises(ToolError):
            execute_tool(personal_ctx, "memory_save", {"kind": "finding", "title": "Blocked"})

        # Bound project write + read + analyze + audit + report
        ctx = ToolContext(db, 3, extras={"scope": SimpleNamespace(project_id=1, writable=True)})
        wb = execute_tool(
            ctx,
            "workbench_save",
            {
                "workbench": "genomics",
                "title": "BRCA1 Panel",
                "payload": {"variants": [{"chrom": "chr17", "pos": 43045700, "ref": "A", "alt": "G"}], "metadata": {"reference_genome": "GRCh38"}},
            },
        )["record"]
        assert execute_tool(ctx, "workbench_list", {"workbench": "genomics"})["total"] == 1
        assert execute_tool(ctx, "workbench_analyze", {"record_id": wb["id"]})["metrics"]["variant_count"] == 1

        mem = execute_tool(ctx, "memory_save", {"kind": "finding", "title": "BRCA1 variant confirmed", "links": [f"workbench:{wb['id']}"]})["item"]
        assert execute_tool(ctx, "memory_search", {"query": "BRCA1"})["total"] == 1
        assert execute_tool(ctx, "reproducibility_check", {})["reproducibility_score"] == 100
        assert execute_tool(ctx, "activity_history", {})["events"]

        # Read-only viewer cannot mutate
        viewer_ctx = ToolContext(db, 2, extras={"scope": SimpleNamespace(project_id=1, writable=False)})
        with pytest.raises(ToolError):
            execute_tool(viewer_ctx, "memory_save", {"kind": "finding", "title": "Denied"})
