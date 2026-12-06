"""Copilot analysis tools (agent/analysis_tools.py) and the ws_search grep options."""
from __future__ import annotations

import math

import pytest

from phonos_app.agent import analysis_tools as at
from phonos_app.agent import tools as registry
from phonos_app.agent import workspace
from phonos_app.agent.tools import ToolContext, ToolError

NAMES = {"A": "ALA", "C": "CYS", "D": "ASP", "E": "GLU", "F": "PHE", "G": "GLY", "H": "HIS", "I": "ILE",
         "K": "LYS", "L": "LEU", "M": "MET", "N": "ASN", "P": "PRO", "Q": "GLN", "R": "ARG", "S": "SER",
         "T": "THR", "V": "VAL", "W": "TRP", "Y": "TYR"}
SEQ = "ACDEFGHIKLMNPQRSTVWY"


def _helix(n, chain="A", shift=(0.0, 0.0, 0.0), rotate=False):
    lines = []
    for i in range(n):
        x, y, z = 2.3 * math.cos(i * 1.745), 2.3 * math.sin(i * 1.745), 1.5 * i
        if rotate:
            x, y = -y, x
        lines.append("ATOM  %5d  CA  %3s %s%4d    %8.3f%8.3f%8.3f  1.00 50.00           C"
                     % (i + 1, NAMES[SEQ[i % 20]], chain, i + 1, x + shift[0], y + shift[1], z + shift[2]))
    return lines


def _pdb(lines):
    return "\n".join(lines) + "\nEND\n"


@pytest.fixture
def ctx():
    return ToolContext(db=None, user_id=1)


def test_tools_are_registered_in_the_bio_pack():
    for name in ("align_sequences", "structure_compare", "structure_contacts", "molecule_similarity"):
        spec = registry.TOOLS[name]
        assert registry.pack_of(spec) == "bio"


def test_align_sequences_reports_identity_and_alignment(ctx):
    result = at.align_sequences(ctx, {"a": "MSKGEELFTGVVPILVELDG", "b": ">q\nMSKGEELFTGVVPILVELDA"})
    assert result["ok"] and result["identity_pct"] == pytest.approx(95.0)
    assert "|" in result["alignment"] and not any(key.startswith("_") for key in result)
    with pytest.raises(ToolError):
        at.align_sequences(ctx, {"a": "MSK"})


def test_structure_compare_superimposes_a_moved_copy(ctx):
    ref = _pdb(_helix(30))
    moved = _pdb(_helix(30, shift=(5, -3, 8), rotate=True))
    result = at.structure_compare(ctx, {"ref_structure": ref, "mobile_structure": moved})
    assert result["rmsd_ca"] < 0.01 and result["tm_score_approx"] > 0.99
    assert result["sequence_identity_pct"] == 100.0


def test_structure_contacts_ligand_and_interface(ctx):
    ligand = _pdb(_helix(30) + ["HETATM  999  O1  ATP A 101       2.000   0.500   6.000  1.00 20.00           O"])
    result = at.structure_contacts(ctx, {"structure": ligand})
    assert result["pocket"] and "ATP" in result["summary"]
    two = _pdb(_helix(20, "A") + _helix(20, "B", shift=(4, 0, 0)))
    result = at.structure_contacts(ctx, {"structure": two})
    assert "Interface A–B" in result["summary"]


def test_molecule_similarity_ranks_and_flags_bad_smiles(ctx):
    result = at.molecule_similarity(ctx, {"smiles": ["CC(=O)Oc1ccccc1C(=O)O", "c1ccccc1", "nonsense"],
                                          "query": "OC(=O)c1ccccc1O", "smarts": "c1ccccc1"})
    assert result["ranked"][0]["smiles"] == "CC(=O)Oc1ccccc1C(=O)O"
    assert "could not be parsed" in result["summary"]
    matrix = at.molecule_similarity(ctx, {"smiles": "CCO\nCCN\nCCC"})["matrix"]
    assert len(matrix) == 3 and matrix[0][0] == 1.0


def test_ws_search_regex_glob_and_context(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace, "root", lambda owner: str(tmp_path))
    (tmp_path / "a.py").write_text("one\ndef alpha():\n    return 1\n")
    (tmp_path / "b.txt").write_text("def beta\n")
    hits = workspace.search(1, r"def \w+\(", "", regex=True, glob="*.py", context=1)["hits"]
    content_hits = [h for h in hits if h.get("line")]
    assert len(content_hits) == 1 and content_hits[0]["path"].endswith("a.py")
    assert "one" in str(content_hits[0])
    assert not workspace.search(1, "DEF", "", case_sensitive=True)["hits"]
