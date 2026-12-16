"""Regression tests for all model output pages (/view_output and /view_user_model_output).

    .venv/bin/python -m pytest tests/test_output_pages_audit.py -q
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from phonos_app.helpers.custom_output import detect_output, read_sidecar_metadata  # noqa: E402
from phonos_app.helpers.proteinmpnn_view import (  # noqa: E402
    extract_sequence_from_pdb_text,
    looks_like_pdb_text,
    parse_mpnn_fasta,
    populate_proteinmpnn_view,
)

SAMPLE_PDB = (
    "ATOM      1  N   MET A   1       1.000   2.000   3.000  1.00 88.50           N\n"
    "ATOM      2  CA  MET A   1       1.500   2.500   3.500  1.00 88.50           C\n"
    "ATOM      3  CA  ALA A   2       4.500   2.500   3.500  1.00 91.00           C\n"
    "ATOM      4  CA  GLY B   1       7.500   2.500   3.500  1.00 84.00           C\n"
    "END\n"
)

SAMPLE_MPNN_FASTA = (
    ">target_backbone, score=1.8200, global_score=1.8200, fixed_chains=[], designed_chains=['A']\n"
    "MKTAYIAKQRQ\n"
    ">T=0.1, sample=1, score=1.1420, global_score=1.1420, seq_recovery=0.4545\n"
    "MKTAYIVKQRE\n"
    ">T=0.1, sample=2, score=1.2890, global_score=1.2890, seq_recovery=0.3636\n"
    "MKTAFIAKQRK\n"
)


def test_custom_output_detects_short_mfasta():
    fmt, content = detect_output({"mfasta": ">d1\nMKTAY\n"}, None, [])
    assert fmt == "fasta"
    assert content.startswith(">d1")


def test_read_sidecar_metadata_inline_and_file_and_path_traversal(tmp_path):
    # Inline takes priority
    inline = read_sidecar_metadata({"metadata": {"scores": [0.9]}}, "j1", [str(tmp_path)])
    assert inline == {"scores": [0.9]}

    # File lookup via metadata_file
    (tmp_path / "j2_metadata.json").write_text(json.dumps({"confidences": {"ptm": 0.88}}), encoding="utf-8")
    from_file = read_sidecar_metadata({"metadata_file": "j2_metadata.json"}, "j2", [str(tmp_path)])
    assert from_file == {"confidences": {"ptm": 0.88}}

    # Default <job_id>_metadata.json fallback
    from_default = read_sidecar_metadata({}, "j2", [str(tmp_path)])
    assert from_default == {"confidences": {"ptm": 0.88}}

    # Path traversal refused
    secret = tmp_path / "secret.json"
    secret.write_text('{"leaked": true}', encoding="utf-8")
    sub = tmp_path / "sub"
    sub.mkdir()
    assert read_sidecar_metadata({"metadata_file": "../secret.json"}, "j3", [str(sub)]) == {}


def test_sidecar_strips_ligandmpnn_packed_pdbs_and_detects_mfasta_and_pdbs():
    from phonos_app.helpers.custom_endpoint_runner import _detect_bio_payload, _extract_sidecar_metadata

    body = {
        "mfasta": ">design_1\nMKTAYIAK\n",
        "scores": [{"overall_confidence": 0.65, "ligand_confidence": 0.71}],
        "model_type": "ligand_mpnn",
        "packed_pdbs": [SAMPLE_PDB * 50],
    }
    sidecar = _extract_sidecar_metadata(body, "mfasta")
    assert "packed_pdbs" not in sidecar
    assert sidecar["packed_pdbs_count"] == 1
    assert sidecar["model_type"] == "ligand_mpnn"
    assert sidecar["scores"][0]["ligand_confidence"] == 0.71

    content, ext = _detect_bio_payload({"mfasta": ">d1\nMKTAYIAKQRQ\n"}, "json")
    assert ext == "fasta" and content.startswith(">d1")

    pdb_content, pdb_ext = _detect_bio_payload({"pdbs": [SAMPLE_PDB]}, "json")
    assert pdb_ext == "pdb" and "ATOM" in pdb_content


def test_proteinmpnn_view_extracts_pdb_sequence_and_parses_fasta_scores(tmp_path):
    assert looks_like_pdb_text(SAMPLE_PDB) is True
    assert looks_like_pdb_text("MKTAYIAKQRQ") is False
    assert extract_sequence_from_pdb_text(SAMPLE_PDB) == "MA/G"

    parsed = parse_mpnn_fasta(SAMPLE_MPNN_FASTA)
    seqs = parsed["sequences"]
    summary = parsed["summary"]
    assert len(seqs) == 3
    assert seqs[0]["is_native"] is True
    assert seqs[1]["is_native"] is False
    assert seqs[1]["score"] == pytest.approx(1.142)
    assert seqs[1]["seq_recovery"] == pytest.approx(0.4545)
    assert seqs[1]["temp"] == pytest.approx(0.1)
    assert summary["designed_count"] == 2
    assert summary["has_native"] is True
    assert summary["best_score"] == pytest.approx(1.142)
    assert summary["avg_recovery_pct"] == pytest.approx(40.9)

    # Full populate helper works for BOTH proteinmpnn-re and type-4
    fasta_file = tmp_path / "job1.fasta"
    fasta_file.write_text(SAMPLE_MPNN_FASTA, encoding="utf-8")
    artifacts = [{"filename": "job1.fasta", "path": str(fasta_file), "size": fasta_file.stat().st_size}]
    meta = {}
    has_pdb = populate_proteinmpnn_view(
        {"job_id": "job1", "model": "type-4", "sequence": SAMPLE_PDB, "output_file": str(fasta_file)},
        str(tmp_path),
        artifacts,
        meta,
    )
    assert has_pdb is True
    assert meta["input_is_pdb"] is True
    assert meta["input_pdb_filename"] == "_input_protein.pdb"
    assert meta["extracted_sequence"] == "MA/G"
    assert len(meta["fasta_sequences"]) == 3
    assert meta["proteinmpnn_summary"]["designed_count"] == 2
    assert (tmp_path / "_input_protein.pdb").is_file()


def test_template_and_js_static_invariants():
    custom_html = (ROOT / "templates" / "view_user_model_output.html").read_text(encoding="utf-8")
    assert "var(--color-border)" not in custom_html
    assert "var(--color-bg-secondary)" not in custom_html
    assert "var(--color-text-muted)" not in custom_html
    assert "css/variables.css" in custom_html
    assert "css/custom_model_output.css" in custom_html
    assert "js/custom_model_output.js" in custom_html
    assert "'running'" in custom_html
    assert "sidecarMetadata" in custom_html
    assert "result_data.raw_output" in custom_html
    assert "link.href = imgData" not in custom_html

    view_html = (ROOT / "templates" / "view_output.html").read_text(encoding="utf-8")
    sidebar_line = view_html.split("structure_sidebar_models =", 1)[1].split("%}", 1)[0]
    assert "msa-search" not in sidebar_line
    assert "proteinmpnn-re" not in sidebar_line
    assert "mpnn_models = ['proteinmpnn-re', 'type-4']" in view_html
    assert "EXTRACTED_SEQUENCE" in view_html
    # Details drawer button exists in top-nav so <=1024px viewports can always open Metrics/Sequence
    top_nav_chunk = view_html.split("</nav>", 1)[0]
    assert "structure-sidebar-toggle" in top_nav_chunk

    ag_html = (ROOT / "templates" / "partials" / "_alphagenome_overview.html").read_text(encoding="utf-8")
    assert "{{ v.model_family }} resources:" in ag_html

    cmo_js = (ROOT / "static" / "js" / "custom_model_output.js").read_text(encoding="utf-8")
    assert ".innerHTML" not in cmo_js
    assert "renderThermoMPNN" in cmo_js
    assert "renderReinvent4" in cmo_js
    assert "renderAdmetAI" in cmo_js
    assert "renderP2Rank" in cmo_js
    assert "renderFoldseek" in cmo_js
    assert "renderAmplify" in cmo_js
    assert "renderProstT5" in cmo_js
    assert "renderEmbeddings" in cmo_js

    # Verify JS parses cleanly with node if installed
    node = subprocess.run(["which", "node"], capture_output=True, text=True)
    if node.returncode == 0 and node.stdout.strip():
        chk = subprocess.run([node.stdout.strip(), "--check", str(ROOT / "static" / "js" / "custom_model_output.js")],
                             capture_output=True, text=True)
        assert chk.returncode == 0, f"JS syntax error: {chk.stderr}"
