"""The subagent composer: what the orchestrator sees about its helpers before it merges their answers."""

from phonos_app.agent.cowork_tools import compose, delegate_result


def _helper(name, answer, *, tools=("pdb_search",), ok=True, steps=2, **extra):
    return {"sub_id": name.lower(), "codename": name, "role": "researcher", "task": "look it up",
            "ok": ok, "answer": answer, "tools_used": list(tools), "steps": steps,
            "error": "" if ok else extra.pop("error", "endpoint down"), **extra}


def test_a_finished_helper_without_tools_is_flagged_as_ungrounded():
    block = compose([_helper("Classic", "Crambin is a small protein with PDB 1CRN. " * 12, tools=[])])
    assert block["helpers"][0]["tools"] == 0
    assert any("used no tool" in flag for flag in block["flags"])


def test_a_failed_helper_leaves_its_part_open():
    block = compose([_helper("Ultra Blue", "", ok=False, error="rate limited")])
    assert block["helpers"][0]["ok"] is False
    assert any("rate limited" in flag and "still open" in flag for flag in block["flags"])


def test_an_endpoint_switch_is_reported_not_hidden():
    block = compose([_helper("Zero", "A real answer with enough words to pass the length check. " * 6,
                             fallback={"from": "OpenCode Go", "to": "Gemini"})])
    assert any("switched endpoint" in flag for flag in block["flags"])


def test_helpers_that_barely_overlap_are_flagged_but_not_judged():
    one = _helper("Classic", "The structure is a three-helix bundle with a hydrophobic core. " * 8)
    two = _helper("Zero", "European competition law treats exclusive dealing under article 102. " * 8)
    block = compose([one, two])
    assert block["pairs"][0]["overlap"] < 0.2
    assert any("barely overlap" in flag for flag in block["flags"])


def test_helpers_with_distinct_tasks_do_not_trigger_false_overlap_warning():
    one = _helper(
        "Classic",
        "UniProt P00533 EGFR tyrosine kinase structure PDB 1M17 resolution 2.6 Angstrom. " * 6,
        task="Search UniProt and PDB for human EGFR crystal structures",
    )
    two = _helper(
        "Zero",
        "RDKit computed Lipinski QED 0.72 and Tanimoto similarity 0.44 for erlotinib scaffold. " * 6,
        task="Calculate RDKit physicochemical descriptors and Tanimoto fingerprints for erlotinib",
    )
    block = compose([one, two])
    assert block["pairs"][0]["distinct_tasks"] is True
    assert not any("barely overlap" in flag for flag in block["flags"])


def test_short_answers_are_flagged_and_the_result_carries_the_block():
    result = delegate_result([_helper("Classic", "Yes.")])
    assert result["ok"] is True and result["verification"]["helpers"][0]["answer_chars"] == 4
    assert any("very short answer" in flag for flag in result["verification"]["flags"])
    assert "not independent proof" in result["hint"]


def test_salvage_work_preserves_partial_notes_and_tool_results():
    from phonos_app.agent import subagents

    salvaged = subagents._salvage_work(
        ["Found EGFR T790M crystal structure 3UG2."],
        [{
            "name": "pdb_search",
            "arguments": {"query": "EGFR T790M"},
            "ok": True,
            "summary": "3 PDB hits including 3UG2",
            "preview": '{"hits": ["3UG2", "4G5J", "5EDP"]}',
        }],
        reason="endpoint 503 overloaded",
        task="Find EGFR T790M structures",
    )
    assert "Partial work salvaged" in salvaged
    assert "3UG2" in salvaged and "pdb_search" in salvaged and "endpoint 503 overloaded" in salvaged

    res = delegate_result([{
        "sub_id": "sub-1",
        "codename": "Astra",
        "role": "researcher",
        "ok": False,
        "partial": True,
        "salvaged": True,
        "error": "endpoint 503 overloaded",
        "answer": salvaged,
        "tools_used": ["pdb_search"],
        "steps": 2,
    }])
    assert res["ok"] is True
    assert "partial work salvaged" in res["summary"]
    assert any("salvaged" in flag and "reuse" in flag for flag in res["verification"]["flags"])
