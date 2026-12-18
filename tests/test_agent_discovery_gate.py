"""Tests for the discovery tool-collection & validation gate (agent/discovery.py)
and its integration into orchestrator, Team Leads, subagents and red team.
"""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("ENABLE_COPILOT", "true")

from phonos_app.agent import discovery, feedback, subagents, teams, tools  # noqa: E402


def _ctx(**extras):
    return tools.ToolContext(db=None, user_id=1, extras=extras)


def test_discovery_tool_registered_core_and_read_only():
    assert "discovery_validation" in tools.TOOLS
    spec = tools.TOOLS["discovery_validation"]
    assert spec.name == "discovery_validation"
    assert tools.pack_of(spec) == "", "discovery_validation must be always offered (core)"
    assert not spec.mutates and not spec.write and spec.category == "Discovery"
    params = spec.parameters
    assert set(params["properties"]) >= {"action", "task", "dossier", "evidence_corpus", "tools_used",
                                         "target", "disease", "modality", "work_mode", "strict"}
    assert params["required"] == ["action"]
    # Read-only subagents (including validator) may call it; it is not a mutator.
    assert "discovery_validation" in subagents.sub_tool_names(is_admin=False, project_scoped=True)


def test_task_assessment_conservative_and_detects_important_discovery():
    generic = discovery.assess_discovery_task("How do I format a FASTA file for ESMFold?")
    assert not generic["is_discovery"]
    assert not generic["important"]
    assert not discovery.requires_gate("How do I format a FASTA file for ESMFold?")

    task = (
        "Important go/no-go decision: find druggable targets suppressing glioblastoma tumor growth "
        "without accelerating neuronal senescence or biological decay"
    )
    a = discovery.assess_discovery_task(task, target="TERT", disease="glioblastoma", modality="small_molecule")
    assert a["is_discovery"] and a["important"]
    assert a["aging_relevant"] and a["structural_relevant"] and a["safety_relevant"]
    assert discovery.requires_gate(task)
    assert discovery.requires_gate("cancer target safety screening", work_mode="baller")


def test_collect_returns_six_lanes_tools_sources_examples_and_coverage():
    res = discovery.tool_discovery_validation(_ctx(), {
        "action": "collect",
        "task": "Prioritize cancer targets that do not accelerate senescence; important portfolio decision",
        "target": "PTEN", "disease": "glioblastoma", "modality": "small_molecule",
    })
    assert res["ok"] and res["applicable"]
    keys = [lane["key"] for lane in res["lanes"]]
    assert keys == ["cross_entity", "dual_lens", "structure_affinity", "safety_admet",
                    "literature_trials", "adversarial_validation"]
    required = set(res["required_lanes"])
    assert {"cross_entity", "dual_lens", "literature_trials", "adversarial_validation"} <= required
    by_key = {lane["key"]: lane for lane in res["lanes"]}
    dual = by_key["dual_lens"]
    assert any("SenMayo" in s or "GenAge" in s or "Open Genes" in s for s in dual["external_sources"])
    assert any("GenAge" in str(c) or "senescence" in str(c) for c in dual["example_calls"])
    assert "PTEN" in str(dual["example_calls"])
    assert "glioblastoma" in str(by_key["literature_trials"]["example_calls"])
    assert by_key["safety_admet"]["phonos_tools"]
    assert all(lane["status"] == "missing" for lane in res["lanes"])
    assert set(res["missing_lanes"]) == required


def test_collect_counts_observed_tools_and_keyword_hits():
    task = "Design a glioblastoma drug target program with an aging trade-off check"
    corpus = "opentargets_search returned targets; p2rank pocket; clinical_trials NCT12345678"
    res = discovery.tool_discovery_validation(_ctx(), {
        "action": "collect", "task": task, "tools_used": ["opentargets_search", "p2rank", "clinical_trials"],
        "evidence_corpus": corpus,
    })
    by_key = {lane["key"]: lane for lane in res["lanes"]}
    assert by_key["cross_entity"]["status"] == "covered"
    assert by_key["structure_affinity"]["status"] == "covered"
    assert by_key["literature_trials"]["status"] == "covered"
    assert by_key["dual_lens"]["status"] == "weak"
    assert "dual_lens" in res["weak_lanes"]


def test_validate_vetoes_missing_lanes_and_ungrounded_ids():
    task = "Important discovery: glioblastoma target suppressing tumor growth without accelerating senescence"
    res = discovery.tool_discovery_validation(_ctx(), {
        "action": "validate", "task": task, "target": "TERT", "disease": "glioblastoma",
        "dossier": "TERT is a great target; PMID:99988877 proves efficacy in glioblastoma.",
        "evidence_corpus": "opentargets_search TERT glioblastoma score 0.8",
        "tools_used": ["opentargets_search"],
    })
    assert res["verdict"] == "VETO"
    assert not res["ok"]
    joined = " ".join(res["critical_issues"])
    assert "99988877" in joined
    assert "dual_lens" in joined
    assert "safety_admet" in joined
    assert res["next_actions"], "VETO must return concrete next calls"
    assert any("discovery_validation" in str(a) or "red_team_lead" in str(a) for a in res["charter"])


def test_validate_pass_on_grounded_six_lane_dossier():
    task = "Important go/no-go: glioblastoma target suppressing tumor growth without accelerating senescence"
    dossier = (
        "PTEN is associated with glioblastoma (PMID:12345678). A terminated trial NCT12345678 stopped for toxicity. "
        "Normal brain expression and SASP burden were checked; structural and ADMET evidence is documented."
    )
    corpus = (
        "opentargets_search PTEN glioblastoma score 0.81 PMID:12345678; gene_expression PTEN brain; "
        "pubmed_search senescence PMID:12345678; pdb_search 1D5R; run_model boltz ipTM 0.88; "
        "drug_label on-target adverse events; gene_constraint LOEUF 0.9; clinical_trials NCT12345678 TERMINATED; "
        "verify_claims passed"
    )
    res = discovery.tool_discovery_validation(_ctx(), {
        "action": "validate", "task": task, "target": "PTEN", "disease": "glioblastoma",
        "modality": "small_molecule", "dossier": dossier, "evidence_corpus": corpus,
        "tools_used": [
            "opentargets_search", "gene_expression", "pubmed_search", "pdb_search", "run_model",
            "drug_label", "gene_constraint", "clinical_trials", "verify_claims",
        ],
    })
    assert res["critical_issues"] == []
    assert res["verdict"] == "PASS", res["warnings"]
    assert set(res["coverage"]["covered"]) == {
        "cross_entity", "dual_lens", "structure_affinity", "safety_admet",
        "literature_trials", "adversarial_validation",
    }
    assert res["verification"] is not None and res["verification"]["ok"]
    assert len(res["red_team_checklist"]) >= 8


def test_validate_conditional_on_license_caveat_or_missing_supporting_lane():
    task = "Important discovery: glioblastoma target with aging/senescence safety screening"
    dossier = "KEGG pathway analysis and GenAge flag the target (PMID:12345678)."
    res = discovery.tool_discovery_validation(_ctx(), {
        "action": "validate", "task": task, "target": "TERT", "disease": "glioblastoma",
        "dossier": dossier,
        "evidence_corpus": (
            "PMID:12345678 KEGG GenAge; opentargets_search; gene_expression; clinical_trials; "
            "drug_label adverse events; verify_claims"
        ),
        "tools_used": ["opentargets_search", "gene_expression", "pubmed_search", "clinical_trials",
                       "drug_label", "verify_claims"],
    })
    assert res["verdict"] == "CONDITIONAL"
    assert res["license_provenance"]["touched"]
    labels = {t["source"] for t in res["license_provenance"]["touched"]}
    assert "KEGG" in labels or "GenAge" in labels
    assert any("License provenance" in w for w in res["warnings"])
    # structure_affinity is not required for this text-only task -> no criticals
    assert res["critical_issues"] == []


def test_charter_specs_and_tool_charter_action():
    task = "Important discovery campaign: cancer target with aging trade-off and structural tractability"
    res = discovery.tool_discovery_validation(_ctx(), {
        "action": "charter", "task": task, "target": "TERT", "disease": "glioblastoma",
        "modality": "small_molecule",
    })
    roles = [item["role"] for item in res["charter"]]
    assert roles[:3] == ["discovery_lead", "literature_lead", "red_team_lead"]
    assert "modeling_lead" in roles
    for item in res["charter"]:
        assert item["task"] and item["exit_criteria"]

    # Non-discovery task yields no charters
    assert discovery.charter_specs(
        discovery.assess_discovery_task("Say hello"), task="Say hello"
    ) == []


def test_validation_requires_dossier_and_task():
    with pytest.raises(tools.ToolError):
        discovery.tool_discovery_validation(_ctx(), {"action": "validate", "dossier": "x"})
    with pytest.raises(tools.ToolError):
        discovery.tool_discovery_validation(_ctx(), {"action": "validate", "task": "cancer target"})
    with pytest.raises(tools.ToolError):
        discovery.tool_discovery_validation(_ctx(), {"action": "bogus", "task": "x"})


def test_teams_subagents_and_feedback_integration():
    # discovery_lead exists, aliases resolve, and every Lead (including red_team_lead) gets the gate tool
    assert "discovery_lead" in teams.LEAD_ROLES
    assert teams.normalise_lead_role("aging") == "discovery_lead"
    assert teams.normalise_lead_role("translational") == "discovery_lead"
    assert "discovery_validation" in teams._LEAD_SHARED_TOOLS
    for role in teams.LEAD_ROLES:
        names = set(teams.lead_tool_names(role, is_admin=True, project_scoped=True, writable=True))
        assert "discovery_validation" in names
    # Red-team prompt explicitly includes the gate and the dual-use aging check
    red_prompt = teams.LEAD_ROLES["red_team_lead"][1]
    assert "discovery_validation" in red_prompt and "senescence" in red_prompt
    assert "discovery_validation" in teams.LEAD_ROLES["discovery_lead"][1]

    # Tier-2 validator subagent + aliases
    assert "validator" in subagents.ROLES
    assert subagents.normalise_role("critic") == "validator"
    assert subagents.normalise_role("red-team") == "validator"
    assert "discovery_validation" in subagents.ROLES["validator"][1]
    assert "research" in subagents.ROLE_PACKS["validator"]

    # Feedback monitor nudges once on an important discovery task until the gate is called
    mon = feedback.TurnMonitor(max_steps=10, discovery_required=True)
    mon.record(1, "opentargets_search", "sig", True, {"ok": True}, category="Science")
    notes = mon.end_step(1)
    kinds = [n.kind for n in notes]
    assert "discovery_gate" in kinds
    assert "discovery_validation" in next(n.text for n in notes if n.kind == "discovery_gate")
    mon.record(2, "gene_expression", "sig2", True, {"ok": True}, category="Science")
    assert "discovery_gate" not in [n.kind for n in mon.end_step(2)]

    mon2 = feedback.TurnMonitor(max_steps=10, discovery_required=True)
    mon2.record(1, "discovery_validation", "sig", True, {"ok": True}, category="Discovery")
    assert "discovery_gate" not in [n.kind for n in mon2.end_step(1)]
