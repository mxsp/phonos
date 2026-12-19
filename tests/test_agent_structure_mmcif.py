"""mmCIF structures (Boltz-2, Chai-1, AlphaFold write .cif) must reach the PDB-column structure tools as PDB.

2026-12-18: Pandora's run_models(diffdock, source_job_id=<Boltz-2 job>) failed with
"…cif has no ATOM records; it is not a usable PDB structure" although the output had 601 ATOM rows.
"""
from phonos_app.agent import model_runs as mr

MMCIF = """data_model
loop_
_atom_site.group_PDB
_atom_site.id
_atom_site.type_symbol
_atom_site.label_atom_id
_atom_site.label_alt_id
_atom_site.label_comp_id
_atom_site.label_asym_id
_atom_site.label_entity_id
_atom_site.label_seq_id
_atom_site.pdbx_PDB_ins_code
_atom_site.Cartn_x
_atom_site.Cartn_y
_atom_site.Cartn_z
_atom_site.occupancy
_atom_site.B_iso_or_equiv
_atom_site.auth_seq_id
_atom_site.auth_comp_id
_atom_site.auth_asym_id
_atom_site.auth_atom_id
_atom_site.pdbx_PDB_model_num
ATOM 1 N N . MET A 1 1 ? 10.558 5.616 6.400 1.00 91.20 1 MET A N 1
ATOM 2 C CA . MET A 1 1 ? 9.510 6.185 7.248 1.00 92.10 1 MET A CA 1
ATOM 3 C C . MET A 1 1 ? 8.200 5.420 7.050 1.00 93.00 1 MET A C 1
ATOM 4 N N . GLN B 2 1 ? 20.100 5.000 6.000 1.00 90.00 1 GLN B N 1
ATOM 5 C CA . GLN B 2 1 ? 19.000 5.800 6.500 1.00 90.50 1 GLN B CA 1
#
"""

PDB = (
    "ATOM      1  N   MET A   1      10.558   5.616   6.400  1.00 91.20           N\n"
    "ATOM      2  CA  MET A   1       9.510   6.185   7.248  1.00 92.10           C\n"
    "END\n"
)


def test_a_pdb_column_reader_sees_nothing_in_raw_mmcif_but_the_converted_text_has_both_chains():
    assert mr.pdb_inventory(MMCIF)["chains"] == {}                    # the bug: raw mmCIF has no PDB columns
    chains = mr.pdb_inventory(mr._as_pdb(MMCIF))["chains"]
    assert sorted(chains) == ["A", "B"] and sorted(chains["A"]) == [1]


def test_pdb_text_and_unconvertible_text_pass_through_unchanged():
    assert mr._as_pdb(PDB) == PDB
    assert mr._as_pdb("") == ""
    broken = "data_x\nloop_\n_atom_site.id\nnot a table\n"
    assert mr._as_pdb(broken) == broken                                # reported by the caller, not swallowed


def test_structure_input_converts_an_inline_mmcif_for_every_caller():
    text, label, pdb_id = mr._structure_input(None, {"structure": MMCIF})
    assert label == "inline structure" and pdb_id == ""
    assert sorted(mr.pdb_inventory(text)["chains"]) == ["A", "B"]
    assert mr.chain_residues(text, "A")                                  # the template path reads the same columns
