"""Split a predicted or experimental protein+ligand complex (PDB/mmCIF) into its parts.

OpenFold3 / Boltz2 / Chai and RCSB crystal structures return bound ligands baked
into a single combined structure file (as HETATM records, or in predicted mmCIFs
sometimes as ATOM records with non-polymer comp_ids). For the viewer and 2D
interaction diagram we offer:

    * the combined complex (as-returned)            -> rendered by default
    * the protein only (combined minus the ligand)  -> opt-in
    * the ligand on its own, as an SDF              -> opt-in / downloadable / 2D map

No heavy dependencies: RDKit is used when present (proper bond perception),
otherwise a bond-less/distance-bonded V2000 block is emitted.
"""

from typing import Dict, List, Optional, Tuple

# Waters and monatomic ions are never the ligand of interest — drop them from
# both the ligand SDF and the "is there a ligand?" check.
_WATER_OR_ION = frozenset({
    'HOH', 'WAT', 'H2O', 'DOD', 'SOL', 'TIP', 'TIP3',
    'NA', 'CL', 'MG', 'CA', 'ZN', 'K', 'FE', 'FE2', 'MN', 'CU', 'CO', 'NI',
    'CD', 'BR', 'IOD', 'HG', 'LI', 'CS', 'RB', 'SR', 'BA', 'AL', 'AU', 'AG',
})

# Standard polymer residues (amino acids + common modified AAs + DNA/RNA) so
# mmCIF files that tag small-molecule ligands with group_PDB=ATOM still separate
# protein/nucleic chains cleanly from bound ligands.
_POLYMER_RESNAMES = frozenset({
    'ALA', 'ARG', 'ASN', 'ASP', 'CYS', 'GLN', 'GLU', 'GLY', 'HIS', 'ILE',
    'LEU', 'LYS', 'MET', 'PHE', 'PRO', 'SER', 'THR', 'TRP', 'TYR', 'VAL',
    'MSE', 'SEC', 'PYL', 'ASX', 'GLX', 'UNK', 'HID', 'HIE', 'HIP', 'CYX',
    'CYM', 'ASH', 'GLH', 'LYN', 'SEP', 'TPO', 'PTR', 'CSO', 'CME',
    'A', 'C', 'G', 'U', 'I', 'DA', 'DC', 'DG', 'DT', 'DU', 'DI',
    'ADE', 'CYT', 'GUA', 'URA', 'THY',
})

# Covalent radii (Å, Cordero et al.) for distance-based bond perception.
_COVALENT_RADII = {
    'H': 0.31, 'B': 0.84, 'C': 0.76, 'N': 0.71, 'O': 0.66, 'F': 0.57,
    'P': 1.07, 'S': 1.05, 'CL': 1.02, 'BR': 1.20, 'I': 1.39, 'SI': 1.11,
    'SE': 1.20, 'NA': 1.66, 'MG': 1.41, 'K': 2.03, 'CA': 1.76, 'ZN': 1.22,
    'FE': 1.32, 'MN': 1.39, 'CO': 1.26, 'NI': 1.24, 'CU': 1.32,
}
_DEFAULT_RADIUS = 0.77
_BOND_TOLERANCE = 0.45

# Elements kept as themselves when rebuilding a ligand for RDKit; anything else
# is approximated as carbon so connectivity perception still produces a drawable
# skeleton.
_SDF_ELEMENTS = frozenset({
    'C', 'N', 'O', 'S', 'P', 'F', 'CL', 'BR', 'I', 'H', 'B', 'SE', 'SI', 'AS',
})


def _tokenize_cif_row(line: str) -> List[str]:
    """Split one mmCIF data row into tokens, honoring single/double quotes."""
    out: List[str] = []
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if ch in (' ', '\t'):
            i += 1
            continue
        if ch in ("'", '"'):
            j = i + 1
            while j < n and not (line[j] == ch and (j + 1 == n or line[j + 1] in (' ', '\t'))):
                j += 1
            out.append(line[i + 1:j])
            i = j + 1
            continue
        k = i
        while k < n and line[k] not in (' ', '\t'):
            k += 1
        out.append(line[i:k])
        i = k
    return out


def _cif_col(parts: List[str], col: Dict[str, int], names: Tuple[str, ...], default: str = '') -> str:
    for name in names:
        idx = col.get(name)
        if idx is not None and idx < len(parts):
            val = parts[idx]
            if val not in ('.', '?'):
                return val
    return default


def _parse_cif_atom_records(lines: List[str]) -> List[dict]:
    """Parse first-model _atom_site records from an mmCIF using actual header columns."""
    records: List[dict] = []
    in_loop = False
    fields: List[str] = []
    col: Dict[str, int] = {}
    first_model: Optional[str] = None
    in_atom_site = False

    for raw in lines:
        s = raw.strip()
        if s == 'loop_':
            if in_atom_site and records:
                break
            in_loop = True
            in_atom_site = False
            fields = []
            col = {}
            continue
        if s.startswith('_atom_site.'):
            in_atom_site = True
            in_loop = True
            col[s[11:].split()[0]] = len(fields)
            fields.append(s)
            continue
        if not in_atom_site or not fields:
            continue
        if not s or s[0] in ('#', '_'):
            if records:
                break
            continue
        parts = _tokenize_cif_row(s)
        if len(parts) < len(fields):
            continue

        model_num = _cif_col(parts, col, ('pdbx_PDB_model_num',), '')
        if model_num:
            if first_model is None:
                first_model = model_num
            elif model_num != first_model:
                break

        alt_id = _cif_col(parts, col, ('label_alt_id',), '')
        if alt_id and alt_id.upper() not in ('A', '1'):
            continue

        group = _cif_col(parts, col, ('group_PDB',), 'ATOM').upper()
        atom_id = _cif_col(parts, col, ('id',), str(len(records) + 1))
        atom_name = _cif_col(parts, col, ('auth_atom_id', 'label_atom_id'), 'C')
        resname = _cif_col(parts, col, ('auth_comp_id', 'label_comp_id'), '').upper()
        auth_chain = _cif_col(parts, col, ('auth_asym_id',), '')
        label_chain = _cif_col(parts, col, ('label_asym_id',), '')
        chain = auth_chain or label_chain or 'A'
        resnum = _cif_col(parts, col, ('auth_seq_id', 'label_seq_id'), '')
        element = _cif_col(parts, col, ('type_symbol',), '') or (atom_name[0] if atom_name else 'C')

        try:
            x = float(_cif_col(parts, col, ('Cartn_x',), 'nan'))
            y = float(_cif_col(parts, col, ('Cartn_y',), 'nan'))
            z = float(_cif_col(parts, col, ('Cartn_z',), 'nan'))
        except ValueError:
            continue
        if x != x or y != y or z != z:
            continue

        records.append({
            'group': group,
            'atom_id': atom_id,
            'atom_name': atom_name,
            'resname': resname,
            'chain': chain,
            'auth_chain': auth_chain,
            'label_chain': label_chain,
            'resnum': str(resnum),
            'x': x, 'y': y, 'z': z,
            'element': element.upper()[:2],
            'raw': raw.rstrip('\n'),
        })
    return records


def _parse_pdb_atom_records(lines: List[str]) -> List[dict]:
    """Parse first-model ATOM/HETATM records from a PDB, filtering altLoc to primary conformer."""
    records: List[dict] = []
    saw_model = False
    for raw in lines:
        line = raw.rstrip('\n')
        if line.startswith('MODEL '):
            if saw_model:
                break
            saw_model = True
            continue
        if line.startswith('ENDMDL') and records:
            break
        rec = line[:6].strip()
        if rec not in ('ATOM', 'HETATM') or len(line) < 54:
            continue
        alt = line[16:17].strip().upper()
        if alt and alt not in ('A', '1'):
            continue
        atom_id = line[6:11].strip() or str(len(records) + 1)
        atom_name = line[12:16].strip()
        resname = line[17:20].strip().upper()
        chain = line[21:22].strip()
        resnum = line[22:26].strip()
        try:
            x = float(line[30:38])
            y = float(line[38:46])
            z = float(line[46:54])
        except ValueError:
            continue
        element = (line[76:78].strip() if len(line) >= 78 else '') or (atom_name.lstrip('0123456789')[:1] or 'C')
        records.append({
            'group': rec,
            'atom_id': atom_id,
            'atom_name': atom_name,
            'resname': resname,
            'chain': chain,
            'auth_chain': chain,
            'label_chain': chain,
            'resnum': resnum,
            'x': x, 'y': y, 'z': z,
            'element': element.upper()[:2],
            'raw': line,
        })
    return records


def _is_ligand_record(rec: dict, is_cif: bool) -> bool:
    """True when a parsed atom record belongs to a small-molecule ligand (non-polymer, non-water/ion)."""
    resname = rec['resname']
    if not resname or resname in _WATER_OR_ION:
        return False
    if resname in _POLYMER_RESNAMES:
        return False
    # In PDB, accept HETATM (and non-polymer ATOM if explicitly non-standard).
    # In mmCIF, predicted complexes (Boltz2/OpenFold3/Chai) frequently write ligands as ATOM.
    if is_cif:
        return True
    return rec['group'] == 'HETATM'


def _matches_selector_record(rec: dict, selector: Optional[dict]) -> bool:
    """True when a ligand record matches an optional {chain, resnum, resname} selector."""
    if not selector:
        return True
    if selector.get('resname') and str(selector['resname']).strip().upper() != rec['resname']:
        return False
    if selector.get('chain') not in (None, ''):
        want_chain = str(selector['chain']).strip()
        if want_chain not in (rec['chain'], rec.get('auth_chain', ''), rec.get('label_chain', '')):
            return False
    if selector.get('resnum') not in (None, ''):
        if str(selector['resnum']).strip() != str(rec['resnum']).strip():
            return False
    return True


def _extract_ligand_records(structure_text: str, is_cif: bool,
                            selector: Optional[dict] = None) -> List[dict]:
    lines = structure_text.split('\n')
    records = _parse_cif_atom_records(lines) if is_cif else _parse_pdb_atom_records(lines)
    return [
        r for r in records
        if _is_ligand_record(r, is_cif) and _matches_selector_record(r, selector)
    ]


def list_ligand_residues(structure_text: str, fmt: str) -> List[dict]:
    """Every distinct non-water/ion ligand residue in a structure (first model)."""
    if not structure_text:
        return []
    is_cif = (fmt or '').lower() in ('cif', 'mmcif')
    found = {}
    order = []
    for rec in _extract_ligand_records(structure_text, is_cif):
        key = (rec['chain'], rec['resnum'], rec['resname'])
        if key not in found:
            found[key] = {
                'chain': rec['chain'],
                'resnum': rec['resnum'],
                'resname': rec['resname'],
                'atom_count': 0,
            }
            order.append(key)
        found[key]['atom_count'] += 1
    # Drop stray single-atom hits that slipped past ion names
    return [found[key] for key in order if found[key]['atom_count'] >= 2]


def _perceive_bonds(coords) -> List[tuple]:
    """Single bonds between atoms within covalent range, as 0-based (i, j) pairs."""
    bonds = []
    n = len(coords)
    for i in range(n):
        xi, yi, zi, ei = coords[i]
        ri = _COVALENT_RADII.get(ei, _DEFAULT_RADIUS)
        for j in range(i + 1, n):
            xj, yj, zj, ej = coords[j]
            cutoff = ri + _COVALENT_RADII.get(ej, _DEFAULT_RADIUS) + _BOND_TOLERANCE
            dx, dy, dz = xi - xj, yi - yj, zi - zj
            d2 = dx * dx + dy * dy + dz * dz
            if 0.16 < d2 <= cutoff * cutoff:
                bonds.append((i, j))
    return bonds


def _molblock_has_bonds(molblock: str) -> bool:
    """True when a V2000 mol block's counts line declares at least one bond."""
    try:
        return int(molblock.split('\n')[3][3:6]) > 0
    except (IndexError, ValueError):
        return False


def _records_to_sdf_simple(records: List[dict]) -> Optional[str]:
    """Distance-bonded V2000 SDF fallback (no RDKit required)."""
    if not records:
        return None
    resname = records[0]['resname'] or 'LIG'
    coords_list = [(r['x'], r['y'], r['z'], r['element']) for r in records]
    bonds = _perceive_bonds(coords_list)
    out = [
        f"{resname}\n",
        "  Phonos\n\n",
        f"{len(coords_list):3d}{len(bonds):3d}  0  0  0  0  0  0  0  0999 V2000\n",
    ]
    for x, y, z, element in coords_list:
        out.append(f"{x:10.4f}{y:10.4f}{z:10.4f} {element.ljust(2)} 0  0  0  0  0  0  0  0  0  0  0  0\n")
    for i, j in bonds:
        out.append(f"{i + 1:3d}{j + 1:3d}  1  0\n")
    out.append("M  END\n$$$$\n")
    return ''.join(out)


def _records_to_sdf(records: List[dict]) -> Optional[str]:
    """SDF for the extracted ligand atoms, with RDKit bonds when available."""
    if not records:
        return None
    try:
        from rdkit import Chem
        from rdkit.Chem import rdDetermineBonds
    except ImportError:
        return _records_to_sdf_simple(records)

    try:
        mol = Chem.RWMol()
        coords = []
        resname = records[0]['resname'] or 'LIG'
        for r in records:
            element = r['element'].upper()
            atom = (Chem.Atom(element.capitalize()) if element in _SDF_ELEMENTS
                    else Chem.Atom('C'))
            mol.AddAtom(atom)
            coords.append((r['x'], r['y'], r['z']))

        if not coords:
            return None

        conf = Chem.Conformer(len(coords))
        for idx, xyz in enumerate(coords):
            conf.SetAtomPosition(idx, xyz)
        mol.AddConformer(conf, assignId=True)

        perceived = mol.GetMol()
        sdf = None
        try:
            rdDetermineBonds.DetermineConnectivity(perceived)
            for atom in perceived.GetAtoms():
                atom.SetNoImplicit(False)
                atom.SetNumExplicitHs(0)
                atom.SetNumRadicalElectrons(0)
            try:
                Chem.SanitizeMol(perceived)
            except Exception:
                perceived.UpdatePropertyCache(strict=False)
            sdf = Chem.MolToMolBlock(perceived, kekulize=False)
        except Exception:
            sdf = None

        if sdf and _molblock_has_bonds(sdf):
            header = f"{resname}\n     RDKit          3D\n\n"
            return header + sdf.split('\n', 3)[-1] + "$$$$\n"
        return _records_to_sdf_simple(records)
    except Exception:
        return _records_to_sdf_simple(records)


def structure_has_ligand(structure_text: str, fmt: str) -> bool:
    """True when the structure carries a real (non-water/ion) ligand."""
    if not structure_text:
        return False
    is_cif = (fmt or '').lower() in ('cif', 'mmcif')
    return bool(list_ligand_residues(structure_text, 'cif' if is_cif else 'pdb'))


def extract_ligand_sdf(structure_text: str, fmt: str,
                       selector: Optional[dict] = None) -> Optional[str]:
    """Ligand atoms of a complex as an SDF string, or None if there is none."""
    if not structure_text:
        return None
    is_cif = (fmt or '').lower() in ('cif', 'mmcif')
    records = _extract_ligand_records(structure_text, is_cif, selector)
    if not records:
        return None
    # If no selector was passed and multiple ligand instances exist, keep
    # backwards-compatible multi-HETATM behaviour unless they are identical copies.
    return _records_to_sdf(records)


def extract_protein_only(structure_text: str, fmt: str) -> Optional[str]:
    """Complex with ligand records removed, or None if not parseable."""
    if not structure_text:
        return None
    is_cif = (fmt or '').lower() in ('cif', 'mmcif')
    if not is_cif:
        protein_lines = [ln.rstrip('\n') for ln in structure_text.split('\n')
                         if not ln.startswith('HETATM')]
        result = '\n'.join(protein_lines)
        return result if 'ATOM' in result else None

    # For mmCIF, drop HETATM lines as well as non-polymer ATOM lines in _atom_site
    lines = structure_text.split('\n')
    in_atom_site = False
    fields: List[str] = []
    col: Dict[str, int] = {}
    out_lines: List[str] = []
    for raw in lines:
        s = raw.strip()
        if s == 'loop_':
            in_atom_site = False
            fields = []
            col = {}
            out_lines.append(raw.rstrip('\n'))
            continue
        if s.startswith('_atom_site.'):
            in_atom_site = True
            col[s[11:].split()[0]] = len(fields)
            fields.append(s)
            out_lines.append(raw.rstrip('\n'))
            continue
        if in_atom_site and fields:
            if not s or s[0] in ('#', '_'):
                in_atom_site = False
                out_lines.append(raw.rstrip('\n'))
                continue
            parts = _tokenize_cif_row(s)
            if len(parts) >= len(fields):
                grp = _cif_col(parts, col, ('group_PDB',), 'ATOM').upper()
                resn = _cif_col(parts, col, ('auth_comp_id', 'label_comp_id'), '').upper()
                if grp == 'HETATM' or (resn and resn not in _POLYMER_RESNAMES):
                    continue
        out_lines.append(raw.rstrip('\n'))
    result = '\n'.join(out_lines)
    if '_atom_site.' in result or 'ATOM' in result:
        return result
    return None
