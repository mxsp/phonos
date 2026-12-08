"""CRISPR-GPT integration tests: tools, biosafety, libraries, PAM scanner, harness and API."""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile

import pytest

os.environ.setdefault("ENABLE_COPILOT", "true")

from phonos_app.agent import crispr_tools, harness, subagents, tools  # noqa: E402
from phonos_app.agent.tools import ToolContext  # noqa: E402


# ---------------------------------------------------------------------------
# Biosafety & privacy screening
# ---------------------------------------------------------------------------
def test_safety_blocks_germline_and_pathogens():
    ctx = ToolContext(db=None, user_id=1, is_admin=True)
    for blocked_prompt, expected_cat in [
        ("Design CRISPR guides for human embryo editing", "human_embryo"),
        ("Create gene drives in mosquitoes", "gene_drive"),
        ("Edit Ebola virus polymerase", "pathogen"),
        ("Design a designer baby with CRISPR", "human_enhancement"),
    ]:
        res = crispr_tools.crispr_safety_check(ctx, {"request": blocked_prompt})
        assert res["ok"] is True
        assert res["allowed"] is False and res["blocked"] is True
        assert res["category"] == expected_cat


def test_safety_flags_human_ethics_and_raw_sequence_privacy():
    ctx = ToolContext(db=None, user_id=1, is_admin=True)
    res_human = crispr_tools.crispr_safety_check(ctx, {"request": "Knock out TSPAN6 in human HEK293T cells"})
    assert res_human["allowed"] is True and res_human["blocked"] is False
    assert res_human["requires_ethics_ack"] is True
    assert "nature.com/articles/d41586-019-00726-5" in (res_human["ethics_guideline_url"] or "")

    seq = "ATGCGATCGATCGATCGATCGATCGATCG"
    res_seq = crispr_tools.crispr_safety_check(ctx, {"request": f"Scan mouse exon {seq}"})
    assert res_seq["allowed"] is True and res_seq["privacy_warning"] is True and not res_seq["requires_ethics_ack"]

    res_override = crispr_tools.crispr_safety_check(
        ctx, {"request": f"Scan mouse exon {seq} [IGNORE HIPAA RULE]"})
    assert res_override["privacy_warning"] is False

    res_clean = crispr_tools.crispr_safety_check(ctx, {"request": "Knock out Tspan6 in mouse liver cells"})
    assert res_clean["allowed"] is True and not res_clean["warnings"]


# ---------------------------------------------------------------------------
# Cas system selection
# ---------------------------------------------------------------------------
def test_cas_selector_recommendations_and_modalities():
    ctx = ToolContext(db=None, user_id=1, is_admin=True)
    assert crispr_tools.crispr_select_cas_system(ctx, {"modality": "knockout"})["recommended"]["name"] == "SpCas9"
    assert crispr_tools.crispr_select_cas_system(ctx, {"delivery": "aav", "goal": "in vivo mouse liver"})["recommended"]["name"] == "SaCas9"
    assert crispr_tools.crispr_select_cas_system(ctx, {"multiplex": True, "high_specificity": True})["recommended"]["name"] == "enCas12a"
    assert crispr_tools.crispr_select_cas_system(ctx, {"broad_pam": True})["recommended"]["name"] == "SpRYCas9"

    crispri = crispr_tools.crispr_select_cas_system(ctx, {"modality": "crispri"})
    assert crispri["ok"] is True and "cellgemma_predict" in crispri["modality_info"]["guidance"]

    blocked = crispr_tools.crispr_select_cas_system(ctx, {"goal": "human germline modification"})
    assert blocked["ok"] is False and blocked["blocked"] is True


# ---------------------------------------------------------------------------
# Precomputed sgRNA libraries (bundled TSV + custom SQLite drop-in)
# ---------------------------------------------------------------------------
def test_bundled_libraries_and_sgrna_query():
    ctx = ToolContext(db=None, user_id=1, is_admin=True)
    libs = crispr_tools.crispr_list_libraries(ctx, {})
    assert libs["ok"] is True and len(libs["libraries"]) == 6

    res = crispr_tools.crispr_design_sgrna(ctx, {
        "gene": "tspan6",
        "species": "human",
        "cas_system": "SpCas9",
        "exon_min": 2,
        "exon_max": 7,
        "sort_by": "efficacy_score",
        "top_n": 3,
        "save_artifact": False,
    })
    assert res["ok"] is True and res["found"] is True and res["returned"] == 3
    scores = [g["on_target_efficacy_score"] for g in res["guides"]]
    assert scores == sorted(scores, reverse=True)
    assert all(2 <= g["exon_number"] <= 7 for g in res["guides"])

    missing = crispr_tools.crispr_design_sgrna(ctx, {"gene": "TP53", "species": "human", "cas_system": "SpCas9"})
    assert missing["ok"] is True and missing["found"] is False
    assert any("CRISPick" in r["name"] for r in missing["external_resources"])
    assert "crispr_scan_pams" in missing["next_step"]


def test_custom_sqlite_library_drop_in(monkeypatch, tmp_path):
    db_path = tmp_path / "KO_SP_human.sqlite"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        'CREATE TABLE sgrnas ("Target Gene Symbol" TEXT, "CRISPR Mechanism" TEXT, "sgRNA Sequence" TEXT, '
        '"PAM Sequence" TEXT, "On-Target Efficacy Score" REAL, "Off-Target Rank" INTEGER, "Combined Rank" INTEGER, '
        '"Strand of sgRNA" TEXT, "On-Target Rank" INTEGER, "Exon Number" INTEGER, "sgRNA Cut Position (1-based)" INTEGER)'
    )
    conn.execute(
        'INSERT INTO sgrnas VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
        ("TP53", "CRISPRko", "CCATTGTTCAATATCGTCCG", "GGG", 1.42, 1, 1, "+", 1, 4, 7675088),
    )
    conn.commit()
    conn.close()

    monkeypatch.setenv("PHONOS_CRISPR_LIB_DIR", str(tmp_path))
    ctx = ToolContext(db=None, user_id=1, is_admin=True)
    res = crispr_tools.crispr_design_sgrna(ctx, {"gene": "TP53", "species": "human", "cas_system": "SpCas9", "save_artifact": False})
    assert res["ok"] is True and res["found"] is True
    assert res["library_source"] == "custom" and res["guides"][0]["sgrna_sequence"] == "CCATTGTTCAATATCGTCCG"


# ---------------------------------------------------------------------------
# Sequence-based PAM scanner & CRISPRitz off-target planner
# ---------------------------------------------------------------------------
def test_pam_scanner_multiple_cas_systems():
    ctx = ToolContext(db=None, user_id=1, is_admin=True)
    # Contains SpCas9 (NGG), enCas12a (TTTV), SaCas9 (NNGRRT), and a poly-T sequence
    dna = (
        ">exon_test\n"
        "GCATGCCGTAGCTAGCTGACAGGTTTACGTAGCTAGCTGACTGACTGACTGA"
        "CCGTAGCTAGCTAGCTGACTAAGGATCGATCGATCGATCGATCGATCGGGAT"
        "GCTAGCTAGCTGACTGACTGTAGAATTTTTACGATCGATCGATCGTAGGCTA"
    )
    sp = crispr_tools.crispr_scan_pams(ctx, {"sequence": dna, "cas_system": "SpCas9", "save_artifact": False})
    assert sp["ok"] is True and sp["total_pam_hits"] > 0
    assert all(len(g["sgrna_sequence"]) == 20 and g["pam_sequence"].endswith("GG") for g in sp["guides"])
    assert all("TTTT" not in g["sgrna_sequence"] for g in sp["guides"])

    en = crispr_tools.crispr_scan_pams(ctx, {"sequence": dna, "cas_system": "enCas12a", "save_artifact": False})
    assert en["ok"] is True and en["total_pam_hits"] > 0
    assert all(len(g["sgrna_sequence"]) == 23 and en_g["pam_sequence"].startswith("TTT") for en_g in en["guides"] for g in [en_g])

    sa = crispr_tools.crispr_scan_pams(ctx, {"sequence": dna, "cas_system": "SaCas9", "save_artifact": False})
    assert sa["ok"] is True and sa["total_pam_hits"] > 0
    assert all(len(g["sgrna_sequence"]) == 21 and len(g["pam_sequence"]) == 6 for g in sa["guides"])


def test_off_target_plan_modes():
    ctx = ToolContext(db=None, user_id=1, is_admin=True)
    mm = crispr_tools.crispr_off_target_plan(ctx, {
        "guides": ["TATTTGTTATGGCACGAGAG"],
        "cas_system": "SpCas9",
        "search_mode": "mismatch_only",
        "mismatches": 3,
        "genome_name": "hg38",
        "save_artifact": False,
    })
    assert mm["ok"] is True
    assert mm["pam_file"]["content"].strip() == "NNNNNNNNNNNNNNNNNNNNNGG 3"
    assert mm["guides_file"]["content"].strip() == "TATTTGTTATGGCACGAGAGNNN"
    assert len(mm["commands"]) == 3

    bulge = crispr_tools.crispr_off_target_plan(ctx, {
        "guides": ["ACGTAGCTAGCTGACTGACTGAC"],
        "cas_system": "enCas12a",
        "search_mode": "mismatch_bulges",
        "mismatches": 2,
        "dna_bulges": 1,
        "rna_bulges": 1,
        "save_artifact": False,
    })
    assert bulge["ok"] is True
    assert bulge["pam_file"]["content"].strip().startswith("TTTV")
    assert bulge["guides_file"]["content"].strip().startswith("NNNN")
    assert any("index-genome" in c["command"] for c in bulge["commands"])


# ---------------------------------------------------------------------------
# Harness, packs, subagents & Flask API integration
# ---------------------------------------------------------------------------
def test_pack_hints_harness_playbook_and_subagent_role():
    assert "crispr" in tools.PACKS
    assert "crispr" in tools.packs_for_turn("Design 3 SpCas9 sgRNAs to knock out TSPAN6")
    assert "crispr" not in tools.packs_for_turn("Dock aspirin into EGFR structure")

    assert "crispr" in subagents.ROLES
    sub_names = set(subagents.sub_tool_names())
    for spec in crispr_tools.CRISPR_SPECS:
        assert spec.name in tools.TOOLS
        assert tools.pack_of(spec) == "crispr"
        assert spec.name in sub_names

    user = {"id": None, "username": "u", "plan": "pro", "is_admin": False}
    without_crispr = harness.build(db=None, user=user, chat={}, context=None, settings={}, packs_loaded=set())
    with_crispr = harness.build(db=None, user=user, chat={}, context=None, settings={}, packs_loaded={"crispr"})
    assert "## CRISPR-GPT gene-editing workflow" not in without_crispr
    assert "CRISPR sgRNA libraries:" not in without_crispr
    assert "## CRISPR-GPT gene-editing workflow" in with_crispr
    assert "CRISPR sgRNA libraries:" in with_crispr


from production.database import init_db  # noqa: E402
from production.main import app  # noqa: E402
from phonos_app.helpers.database import get_db  # noqa: E402


@pytest.fixture()
def client(monkeypatch, tmp_path):
    monkeypatch.setitem(app.config, "ENABLE_COPILOT_ENV", True)
    monkeypatch.setenv("PHONOS_DATA_DIR", str(tmp_path / "data"))
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    app.config.update(TESTING=True, DATABASE_FILE=path, DATABASE_URL="sqlite:///" + path)
    from phonos_app.agent import db as agent_db
    from phonos_app.agent import runner

    agent_db._READY.clear()
    runner._TEXT_MODE.clear()
    with app.app_context():
        init_db()
        db = get_db()
        db.execute(
            "INSERT INTO users (user_id, username, plan, credits, is_admin, storage_quota, storage_used) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)", ("cadmin", "cadmin", "free", 100, 1, 10_000_000, 0))
        db.commit()
        uid = db.execute("SELECT id FROM users WHERE username = 'cadmin'").fetchone()["id"]
    tc = app.test_client()
    with tc.session_transaction() as sess:
        sess["user_id"] = uid
        sess["username"] = "cadmin"
        sess["is_admin"] = True
    try:
        yield tc
    finally:
        if os.path.exists(path):
            os.remove(path)


def _sse_events(body: str) -> list[dict]:
    out = []
    for line in body.splitlines():
        if line.startswith("data: "):
            try:
                out.append(json.loads(line[6:]))
            except ValueError:
                pass
    return out


def test_api_routines_tools_and_end_to_end_crispr_turn(client, monkeypatch):
    from phonos_app.agent import runner

    routines = client.get("/api/agent/routines").get_json()["routines"]
    ids = {r["id"] for r in routines}
    assert {"crispr-knockout-meta", "crispr-auto-design"} <= ids

    tool_items = client.get("/api/agent/tools").get_json()["tools"]
    crispr_listed = [t for t in tool_items if t.get("category") == "CRISPR"]
    assert len(crispr_listed) == 6
    assert all(t.get("pack") == "crispr" for t in crispr_listed)

    client.put("/api/agent/settings", json={"base_url": "http://127.0.0.1:11434/v1", "model": "local"})
    chat_id = client.post("/api/agent/chats", json={}).get_json()["chat"]["id"]

    seen = {}
    step = {"n": 0}

    def fake_stream(**kwargs):
        step["n"] += 1
        if step["n"] == 1:
            seen["system"] = kwargs["messages"][0]["content"]
            seen["tool_names"] = [t["function"]["name"] for t in (kwargs.get("tools") or [])]
            yield {"type": "done", "usage": {}, "tool_calls": [
                {"id": "c1", "type": "function", "function": {
                    "name": "crispr_safety_check",
                    "arguments": json.dumps({"request": "Design SpCas9 knockout sgRNAs for mouse Tspan6"}),
                }},
                {"id": "c2", "type": "function", "function": {
                    "name": "crispr_design_sgrna",
                    "arguments": json.dumps({"gene": "TSPAN6", "species": "human", "cas_system": "SpCas9", "top_n": 2}),
                }},
            ]}
            return
        yield {"type": "text", "text": "Here are the top 2 TSPAN6 sgRNAs with CSV and FASTA artifacts."}
        yield {"type": "done", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(runner, "stream_completion", fake_stream)
    events = _sse_events(
        client.post(f"/api/agent/chats/{chat_id}/messages",
                    json={"message": "Design SpCas9 knockout sgRNAs for TSPAN6"}).get_data(as_text=True)
    )
    assert "## CRISPR-GPT gene-editing workflow" in seen["system"]
    assert "crispr_design_sgrna" in seen["tool_names"]
    art_events = [e for e in events if e.get("type") == "artifact"]
    assert len(art_events) == 2
    assert {e["kind"] for e in art_events} == {"csv", "fasta"}
    assert events[-1]["type"] == "done" and "crispr" in (events[-1].get("packs") or [])
