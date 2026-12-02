"""Custom Model output detection (phonos_app/helpers/custom_output.py), used by /view_user_model_output.

    .venv/bin/python -m pytest tests/test_custom_output.py -q
"""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from phonos_app.helpers.custom_output import detect_output, read_output_file, sniff  # noqa: E402

PDB = "PARENT N/A\nATOM      1  N   MET A   1      -6.667  -8.675 -19.634  1.00  0.84           N\n"
CIF = "data_job\n_atom_site.group_PDB\nATOM 1 N N MET A 1\n"
SDF = "\n  RDKit 2D\n\n  1  0  0  0  0  0  0  0  0  0999 V2000\nM  END\n$$$$\n"


@pytest.mark.parametrize("text, fmt", [(PDB, "pdb"), ("HEADER x\nATOM  1", "pdb"), (CIF, "cif"), (SDF, "sdf"),
                                       (">seq\nMKT", "fasta"), ('{"a": 1}', None), ("hello", None)])
def test_sniff(text, fmt):
    assert sniff(text) == fmt


def test_inline_results_are_detected():
    assert detect_output({"pdb": PDB}, None, []) == ("pdb", PDB.strip())
    assert detect_output({"pdbs": [PDB]}, None, []) == ("pdb", PDB.strip())  # NIM ESMFold shape
    assert detect_output({"structures": [{"format": "mmcif", "structure": CIF}]}, None, [])[0] == "cif"
    assert detect_output({"something": "x" * 50 + "\n" + PDB * 3}, None, [])[0] == "pdb"


def test_self_hosted_stub_reads_the_saved_file(tmp_path):
    """The runner stores {"format","output_file"} in jobs.message and the structure on disk."""
    (tmp_path / "1a96e3b0-7b1c.pdb").write_text(PDB)
    stub = {"format": "pdb", "output_file": "1a96e3b0-7b1c.pdb", "latency_ms": 183235}
    assert detect_output(stub, "1a96e3b0-7b1c.pdb", [str(tmp_path / "missing"), str(tmp_path)]) == ("pdb", PDB)
    # jobs.output_file empty: fall back to the stub's output_file
    assert detect_output(stub, None, [str(tmp_path)])[0] == "pdb"


def test_json_and_text_files(tmp_path):
    (tmp_path / "j.json").write_text('{"score": 0.9}')
    fmt, content = read_output_file("j.json", [str(tmp_path)])
    assert fmt == "json" and json.loads(content) == {"score": 0.9}
    (tmp_path / "t.txt").write_text("plain")
    assert read_output_file("t.txt", [str(tmp_path)]) == ("text", "plain")
    (tmp_path / "fake.pdb").write_text("not a structure")
    assert read_output_file("fake.pdb", [str(tmp_path)]) == ("text", "not a structure")


@pytest.mark.parametrize("name", ["../secret.pdb", "/etc/passwd", "sub/x.pdb", ".hidden.pdb", "", "a\x00.pdb",
                                  "/tmp/../etc/passwd"])
def test_output_file_cannot_escape_the_output_folder(tmp_path, name):
    (tmp_path / "out").mkdir()
    (tmp_path / "secret.pdb").write_text(PDB)
    assert read_output_file(name, [str(tmp_path / "out")]) == (None, None)


def test_symlink_out_of_folder_is_refused(tmp_path):
    (tmp_path / "out").mkdir()
    (tmp_path / "secret.pdb").write_text(PDB)
    os.symlink(tmp_path / "secret.pdb", tmp_path / "out" / "link.pdb")
    assert read_output_file("link.pdb", [str(tmp_path / "out")]) == (None, None)


def test_oversized_file_is_not_inlined(tmp_path, monkeypatch):
    from phonos_app.helpers import custom_output

    (tmp_path / "big.pdb").write_text(PDB)
    monkeypatch.setattr(custom_output, "MAX_INLINE_BYTES", 10)
    assert read_output_file("big.pdb", [str(tmp_path)]) == (None, None)


def test_absolute_stored_path(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    (out / "job.pdb").write_text(PDB)
    assert read_output_file(str(out / "job.pdb"), [str(out)])[0] == "pdb"
    # Path recorded under another data folder (copied install): found by file name in ours.
    assert read_output_file("/elsewhere/job_outputs/job.pdb", [str(out)])[0] == "pdb"
    # Absolute path outside the folders whose name does not exist inside them: refused.
    (tmp_path / "secret.pdb").write_text(PDB)
    assert read_output_file(str(tmp_path / "secret.pdb"), [str(out)]) == (None, None)
