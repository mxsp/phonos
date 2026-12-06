"""Comparison tools for Copilot: sequences, structures and molecules (the ``bio`` pack).

Exact numbers instead of eyeballing, computed on the server with Biopython and
RDKit (both already Phonos dependencies):

* ``align_sequences``    – pairwise global/local alignment: identity, similarity,
  gaps, coverage and the alignment text,
* ``structure_compare``  – superpose two structures on their CA atoms (Kabsch):
  RMSD, per-residue deviation, approximate TM-score and GDT_TS,
* ``structure_contacts`` – ligand–protein or chain–chain contacts within a
  cutoff, hydrogen-bond candidates and clashes,
* ``molecule_similarity`` – Morgan-fingerprint Tanimoto similarity (ranking
  against a query or a matrix), nearest neighbours, diversity and SMARTS matches.

Structures come from inline text, a project file, a job output or a workspace
file.  For the two-structure tool each side is resolved only from its own
arguments, never from the open page, so ``ref`` and ``mobile`` cannot silently
become the same entity.
"""

from __future__ import annotations

import dataclasses
import io

from . import workspace
from .tools import ToolContext, ToolError, ToolSpec, _int, _ok, _schema, _text

MAX_ALIGN_LEN = 20000
MAX_MOLECULES = 200
MATRIX_LIMIT = 30
THREE_TO_ONE = {
    "ALA": "A", "ARG": "R", "ASN": "N", "ASP": "D", "CYS": "C", "GLN": "Q", "GLU": "E", "GLY": "G", "HIS": "H",
    "ILE": "I", "LEU": "L", "LYS": "K", "MET": "M", "PHE": "F", "PRO": "P", "SER": "S", "THR": "T", "TRP": "W",
    "TYR": "Y", "VAL": "V", "MSE": "M", "SEC": "U", "PYL": "O", "HSD": "H", "HSE": "H", "HIE": "H", "HID": "H",
}
WATER = {"HOH", "WAT", "DOD", "H2O"}
COMMON_ADDITIVES = {"SO4", "PO4", "GOL", "EDO", "PEG", "CL", "NA", "K", "MG", "ZN", "CA", "ACT", "DMS", "FMT"}


# ---------------------------------------------------------------------------
# sequences
# ---------------------------------------------------------------------------
def _clean_sequence(raw, label: str) -> str:
    text = str(raw or "").strip()
    if not text:
        raise ToolError(f'Parameter "{label}" is required (a sequence or FASTA).', kind="invalid_args")
    if text.startswith(">"):
        lines = text.splitlines()
        body = []
        for line in lines[1:]:
            if line.startswith(">"):
                break
            body.append(line)
        text = "".join(body)
    sequence = "".join(ch for ch in text.upper() if ch.isalpha() or ch == "*")
    if not sequence:
        raise ToolError(f"{label} contains no sequence letters.", kind="invalid_args")
    if len(sequence) > MAX_ALIGN_LEN:
        raise ToolError(f"{label} is longer than {MAX_ALIGN_LEN:,} residues.", kind="invalid_args")
    return sequence


def _is_nucleotide(*sequences: str) -> bool:
    letters = set("".join(sequences))
    return bool(letters) and letters <= set("ACGTUN")


def _aligner(kind: str, mode: str):
    from Bio import Align
    from Bio.Align import substitution_matrices

    aligner = Align.PairwiseAligner()
    aligner.mode = "local" if mode == "local" else "global"
    if kind == "protein":
        aligner.substitution_matrix = substitution_matrices.load("BLOSUM62")
        aligner.open_gap_score, aligner.extend_gap_score = -10.0, -0.5
    else:
        aligner.match_score, aligner.mismatch_score = 2.0, -1.0
        aligner.open_gap_score, aligner.extend_gap_score = -5.0, -1.0
    return aligner


def _similar(a: str, b: str, matrix) -> bool:
    try:
        return a == b or matrix[a][b] > 0
    except (KeyError, IndexError):
        return a == b


def align_pair(a: str, b: str, *, kind: str = "auto", mode: str = "global") -> dict:
    """Pairwise alignment statistics (also used by structure_compare)."""
    kind = kind if kind in ("protein", "dna", "rna") else ("dna" if _is_nucleotide(a, b) else "protein")
    aligner = _aligner("protein" if kind == "protein" else "dna", mode)
    alignment = aligner.align(a, b)[0]
    matrix = aligner.substitution_matrix if kind == "protein" else None
    identical = similar = gaps = columns = 0
    pairs: list[tuple[int, int]] = []
    for (a_start, a_end), (b_start, b_end) in zip(*alignment.aligned):
        for offset in range(a_end - a_start):
            i, j = a_start + offset, b_start + offset
            pairs.append((i, j))
            identical += a[i] == b[j]
            similar += _similar(a[i], b[j], matrix) if matrix is not None else a[i] == b[j]
    text_rows = format(alignment).splitlines()
    aligned_a = alignment[0] if hasattr(alignment, "__getitem__") else ""
    aligned_b = alignment[1] if hasattr(alignment, "__getitem__") else ""
    for x, y in zip(str(aligned_a), str(aligned_b)):
        if x == "-" and y == "-":
            continue
        columns += 1
        gaps += x == "-" or y == "-"
    columns = columns or len(pairs)
    return {
        "kind": kind,
        "mode": aligner.mode,
        "score": round(float(alignment.score), 2),
        "length_a": len(a),
        "length_b": len(b),
        "aligned_columns": columns,
        "identical": identical,
        "identity_pct": round(100.0 * identical / columns, 2) if columns else 0.0,
        "identity_of_shorter_pct": round(100.0 * identical / min(len(a), len(b)), 2),
        "similarity_pct": round(100.0 * similar / columns, 2) if columns else 0.0,
        "gaps": gaps,
        "gap_pct": round(100.0 * gaps / columns, 2) if columns else 0.0,
        "coverage_a_pct": round(100.0 * len({i for i, _ in pairs}) / len(a), 2),
        "coverage_b_pct": round(100.0 * len({j for _, j in pairs}) / len(b), 2),
        "alignment": "\n".join(text_rows)[:6000],
        "_pairs": pairs,
    }


def align_sequences(ctx: ToolContext, args: dict) -> dict:  # noqa: ARG001
    a = _clean_sequence(args.get("a") or args.get("sequence_a"), "a")
    b = _clean_sequence(args.get("b") or args.get("sequence_b"), "b")
    mode = str(args.get("mode") or "global").lower()
    result = align_pair(a, b, kind=str(args.get("seq_type") or "auto").lower(), mode=mode)
    result.pop("_pairs", None)
    return _ok(f"{result['mode'].title()} {result['kind']} alignment: {result['identity_pct']}% identity, "
               f"{result['similarity_pct']}% similarity, {result['gaps']} gap column(s) over "
               f"{result['aligned_columns']} columns.", **result)


# ---------------------------------------------------------------------------
# structures
# ---------------------------------------------------------------------------
def _structure_from(ctx: ToolContext, args: dict, prefix: str, *, allow_page: bool) -> tuple[str, str]:
    """Structure text for one side (``prefix`` '' or 'ref_'/'mobile_')."""
    from .bio_tools import _structure_text

    path = _text(args.get(f"{prefix}path"), 600)
    if path:
        owner = (ctx.extras or {}).get("scope") or ctx.user_id
        try:
            data, clean = workspace.read_bytes(owner, path)
        except workspace.WorkspaceError as exc:
            raise ToolError(str(exc), kind="not_found") from exc
        return data.decode("utf-8", "replace"), clean
    sub = {key: args.get(f"{prefix}{key}") for key in ("structure", "file_id", "job_id")
           if args.get(f"{prefix}{key}") not in (None, "")}
    if not sub and not allow_page:
        raise ToolError(f"Give {prefix}structure, {prefix}file_id, {prefix}job_id or {prefix}path.",
                        kind="invalid_args")
    local = ctx if allow_page else dataclasses.replace(ctx, context=None)
    return _structure_text(local, sub)


def _parse_structure(text: str, name: str):
    from Bio.PDB import MMCIFParser, PDBParser

    head = text[:4000].upper()
    is_cif = "_ATOM_SITE." in head or head.lstrip().startswith("DATA_")
    parser = MMCIFParser(QUIET=True) if is_cif else PDBParser(QUIET=True)
    try:
        structure = parser.get_structure(name or "s", io.StringIO(text))
    except Exception as exc:  # noqa: BLE001
        raise ToolError(f"The structure could not be parsed: {exc}", kind="invalid_args") from exc
    models = list(structure)
    if not models:
        raise ToolError("The structure has no models.", kind="invalid_args")
    return models[0]


def _ca_chain(model, chain_id: str | None):
    """``(chain_id, [(residue_label, one_letter, CA atom)])`` for the chosen or first protein chain."""
    chains = [c for c in model if chain_id in (None, "", c.id)]
    if not chains:
        raise ToolError(f"Chain {chain_id} is not in the structure (chains: "
                        f"{', '.join(c.id for c in model)}).", kind="not_found")
    for chain in chains:
        residues = []
        for residue in chain:
            if residue.id[0] != " " and residue.get_resname() not in ("MSE", "SEC"):
                continue
            if "CA" not in residue:
                continue
            label = f"{chain.id}:{residue.get_resname()}{residue.id[1]}{residue.id[2].strip()}"
            residues.append((label, THREE_TO_ONE.get(residue.get_resname(), "X"), residue["CA"], residue.id[1]))
        if len(residues) >= 3:
            return chain.id, residues
    raise ToolError("No protein chain with CA atoms was found.", kind="invalid_args")


def _tm_d0(length: int) -> float:
    return max(0.5, 1.24 * (length - 15) ** (1.0 / 3.0) - 1.8) if length > 21 else 0.5


def structure_compare(ctx: ToolContext, args: dict) -> dict:
    import numpy as np
    from Bio.PDB import Superimposer

    ref_text, ref_name = _structure_from(ctx, args, "ref_", allow_page=False)
    mob_text, mob_name = _structure_from(ctx, args, "mobile_", allow_page=False)
    ref_chain, ref_res = _ca_chain(_parse_structure(ref_text, "ref"), _text(args.get("ref_chain"), 4) or None)
    mob_chain, mob_res = _ca_chain(_parse_structure(mob_text, "mobile"),
                                   _text(args.get("mobile_chain"), 4) or None)
    align_by = str(args.get("align_by") or "sequence").lower()
    if align_by == "resnum":
        by_num = {r[3]: r for r in mob_res}
        pairs = [(r, by_num[r[3]]) for r in ref_res if r[3] in by_num]
        seq_info = {}
    else:
        seq_a = "".join(r[1] for r in ref_res)
        seq_b = "".join(r[1] for r in mob_res)
        info = align_pair(seq_a, seq_b, kind="protein", mode="global")
        pairs = [(ref_res[i], mob_res[j]) for i, j in info.pop("_pairs")]
        seq_info = {"sequence_identity_pct": info["identity_pct"], "sequence_coverage_pct": info["coverage_a_pct"]}
    if len(pairs) < 3:
        raise ToolError("Fewer than 3 residues could be paired; try align_by='resnum' or other chains.",
                        kind="invalid_args")
    fixed = [p[0][2] for p in pairs]
    moving = [p[1][2] for p in pairs]
    sup = Superimposer()
    sup.set_atoms(fixed, moving)
    rotation, translation = sup.rotran
    mob_coords = np.array([a.coord for a in moving]) @ rotation + translation
    ref_coords = np.array([a.coord for a in fixed])
    deviations = np.linalg.norm(ref_coords - mob_coords, axis=1)
    length = len(ref_res)
    d0 = _tm_d0(length)
    tm = float(np.sum(1.0 / (1.0 + (deviations / d0) ** 2)) / length)
    gdt = float(np.mean([np.sum(deviations <= cut) / length for cut in (1, 2, 4, 8)]) * 100)
    worst = np.argsort(-deviations)[:10]
    result = {
        "ref": {"name": ref_name, "chain": ref_chain, "residues": len(ref_res)},
        "mobile": {"name": mob_name, "chain": mob_chain, "residues": len(mob_res)},
        "align_by": "resnum" if align_by == "resnum" else "sequence",
        "paired_residues": len(pairs),
        "rmsd_ca": round(float(sup.rms), 3),
        "tm_score_approx": round(tm, 4),
        "gdt_ts_approx": round(gdt, 2),
        "fraction_within_2A": round(float(np.mean(deviations <= 2.0)), 3),
        "largest_deviations": [{"ref": pairs[i][0][0], "mobile": pairs[i][1][0],
                                "distance_A": round(float(deviations[i]), 2)} for i in worst],
        "note": "TM-score and GDT_TS are computed on the RMSD superposition (not TM-optimised); "
                "use them as approximations.",
        **seq_info,
    }
    return _ok(f"CA RMSD {result['rmsd_ca']} Å over {len(pairs)} paired residues; TM-score ≈ "
               f"{result['tm_score_approx']}, GDT_TS ≈ {result['gdt_ts_approx']}.", **result)


def _residue_label(residue) -> str:
    chain = residue.get_parent().id
    return f"{chain}:{residue.get_resname()}{residue.id[1]}{residue.id[2].strip()}"


def structure_contacts(ctx: ToolContext, args: dict) -> dict:
    from Bio.PDB import NeighborSearch

    text, name = _structure_from(ctx, args, "", allow_page=True)
    model = _parse_structure(text, "s")
    cutoff = max(2.0, min(float(args.get("cutoff_A") or 4.0), 8.0))
    ligand_name = _text(args.get("ligand"), 8).upper()
    chain_a, chain_b = _text(args.get("chain_a"), 4), _text(args.get("chain_b"), 4)
    atoms = [a for a in model.get_atoms() if a.element != "H"]
    search = NeighborSearch(atoms)
    if not (chain_a and chain_b) and not ligand_name:
        hets = sorted({r.get_resname() for r in model.get_residues()
                       if r.id[0].startswith("H_") and r.get_resname() not in WATER | COMMON_ADDITIVES})
        if hets:
            ligand_name = hets[0]
        else:
            chain_ids = [c.id for c in model]
            if len(chain_ids) < 2:
                raise ToolError("No ligand and only one chain: give ligand= or chain_a/chain_b.",
                                kind="invalid_args")
            chain_a, chain_b = chain_ids[0], chain_ids[1]
    if ligand_name:
        ligand_residues = [r for r in model.get_residues() if r.get_resname() == ligand_name]
        if not ligand_residues:
            raise ToolError(f"Ligand {ligand_name} is not in the structure.", kind="not_found")
        ligand = ligand_residues[0]
        contacts: dict[str, dict] = {}
        hbonds, clashes = [], []
        for atom in ligand:
            if atom.element == "H":
                continue
            for other in search.search(atom.coord, cutoff):
                residue = other.get_parent()
                if residue is ligand or residue.get_resname() in WATER:
                    continue
                distance = float(atom - other)
                label = _residue_label(residue)
                entry = contacts.setdefault(label, {"residue": label, "min_distance_A": distance, "atoms": 0})
                entry["atoms"] += 1
                if distance < entry["min_distance_A"]:
                    entry["min_distance_A"] = distance
                    entry["closest"] = f"{atom.get_id()}–{other.get_id()}"
                if atom.element in ("N", "O") and other.element in ("N", "O") and distance <= 3.5:
                    hbonds.append({"ligand_atom": atom.get_id(), "partner": f"{label}.{other.get_id()}",
                                   "distance_A": round(distance, 2)})
                if distance < 2.2:
                    clashes.append({"ligand_atom": atom.get_id(), "partner": f"{label}.{other.get_id()}",
                                    "distance_A": round(distance, 2)})
        rows = sorted(contacts.values(), key=lambda e: e["min_distance_A"])
        for row in rows:
            row["min_distance_A"] = round(row["min_distance_A"], 2)
        return _ok(f"{ligand_name} ({_residue_label(ligand)}) contacts {len(rows)} residue(s) within {cutoff} Å; "
                   f"{len(hbonds)} H-bond candidate(s), {len(clashes)} clash(es).",
                   structure=name, mode="ligand", ligand=_residue_label(ligand), cutoff_A=cutoff,
                   residues=rows[:80], hbond_candidates=sorted(hbonds, key=lambda h: h["distance_A"])[:40],
                   clashes=clashes[:20], pocket=[r["residue"] for r in rows])
    # chain–chain interface
    chain_ids = {c.id for c in model}
    for cid in (chain_a, chain_b):
        if cid not in chain_ids:
            raise ToolError(f"Chain {cid} is not in the structure (chains: {', '.join(sorted(chain_ids))}).",
                            kind="not_found")
    pairs: dict[tuple[str, str], float] = {}
    for atom in model[chain_a].get_atoms():
        if atom.element == "H":
            continue
        for other in search.search(atom.coord, cutoff):
            if other.get_parent().get_parent().id != chain_b:
                continue
            key = (_residue_label(atom.get_parent()), _residue_label(other.get_parent()))
            distance = float(atom - other)
            pairs[key] = min(distance, pairs.get(key, distance))
    side_a = sorted({a for a, _ in pairs})
    side_b = sorted({b for _, b in pairs})
    rows = sorted(({"a": a, "b": b, "min_distance_A": round(d, 2)} for (a, b), d in pairs.items()),
                  key=lambda r: r["min_distance_A"])
    return _ok(f"Interface {chain_a}–{chain_b}: {len(side_a)} + {len(side_b)} residues, {len(rows)} residue "
               f"pair(s) within {cutoff} Å.", structure=name, mode="interface", chain_a=chain_a, chain_b=chain_b,
               cutoff_A=cutoff, interface_a=side_a, interface_b=side_b, pairs=rows[:120])


# ---------------------------------------------------------------------------
# molecules
# ---------------------------------------------------------------------------
def _smiles_list(raw) -> list[str]:
    if isinstance(raw, str):
        items = [line.split()[0] for line in raw.replace(",", "\n").splitlines() if line.strip()]
    elif isinstance(raw, list):
        items = [str(x).strip() for x in raw if str(x).strip()]
    else:
        items = []
    return items[:MAX_MOLECULES]


def molecule_similarity(ctx: ToolContext, args: dict) -> dict:  # noqa: ARG001
    from rdkit import Chem, DataStructs, RDLogger
    from rdkit.Chem import rdFingerprintGenerator

    RDLogger.DisableLog("rdApp.*")
    smiles = _smiles_list(args.get("smiles"))
    query = str(args.get("query") or "").strip()
    smarts = str(args.get("smarts") or "").strip()
    if not smiles:
        raise ToolError('Parameter "smiles" is required (a list or newline-separated SMILES).', kind="invalid_args")
    radius = max(1, min(_int(args.get("radius"), default=2) or 2, 4))
    generator = rdFingerprintGenerator.GetMorganGenerator(radius=radius, fpSize=2048)
    mols, invalid = [], []
    for index, item in enumerate(smiles):
        mol = Chem.MolFromSmiles(item)
        if mol is None:
            invalid.append({"index": index, "smiles": item})
        else:
            mols.append((index, item, mol, generator.GetFingerprint(mol)))
    if not mols:
        raise ToolError("None of the SMILES could be parsed.", kind="invalid_args")
    result: dict = {"molecules": len(mols), "invalid": invalid, "fingerprint": f"Morgan r={radius}, 2048 bits"}
    if smarts:
        pattern = Chem.MolFromSmarts(smarts)
        if pattern is None:
            raise ToolError("The SMARTS pattern is invalid.", kind="invalid_args")
        matched = [{"index": i, "smiles": s, "matches": len(m.GetSubstructMatches(pattern))}
                   for i, s, m, _ in mols if m.HasSubstructMatch(pattern)]
        result["smarts"] = smarts
        result["smarts_matches"] = matched
    if query:
        qmol = Chem.MolFromSmiles(query)
        if qmol is None:
            raise ToolError("The query SMILES is invalid.", kind="invalid_args")
        qfp = generator.GetFingerprint(qmol)
        ranked = sorted(({"index": i, "smiles": s, "tanimoto": round(DataStructs.TanimotoSimilarity(qfp, fp), 4)}
                         for i, s, _, fp in mols), key=lambda r: -r["tanimoto"])
        result["query"] = query
        result["ranked"] = ranked[:100]
        summary = (f"Most similar to the query: {ranked[0]['smiles']} (Tanimoto {ranked[0]['tanimoto']}); "
                   f"{len(mols)} molecule(s) compared.")
    else:
        fps = [fp for *_, fp in mols]
        sims_sum, count = 0.0, 0
        nearest = []
        matrix = []
        for a, (i, s, _, fp) in enumerate(mols):
            row = DataStructs.BulkTanimotoSimilarity(fp, fps)
            others = [(row[b], mols[b][0], mols[b][1]) for b in range(len(mols)) if b != a]
            if others:
                best = max(others)
                nearest.append({"index": i, "smiles": s, "nearest_index": best[1], "tanimoto": round(best[0], 4)})
            sims_sum += sum(row[b] for b in range(a + 1, len(mols)))
            count += len(mols) - a - 1
            if len(mols) <= MATRIX_LIMIT:
                matrix.append([round(v, 3) for v in row])
        mean = sims_sum / count if count else 1.0
        result.update({"mean_pairwise_tanimoto": round(mean, 4), "diversity": round(1 - mean, 4),
                       "nearest_neighbours": nearest[:100]})
        if matrix:
            result["matrix"] = matrix
        summary = (f"{len(mols)} molecule(s): mean pairwise Tanimoto {result['mean_pairwise_tanimoto']} "
                   f"(diversity {result['diversity']}).")
    if invalid:
        summary += f" {len(invalid)} SMILES could not be parsed."
    if smarts:
        summary += f" {len(result['smarts_matches'])} match the SMARTS pattern."
    return _ok(summary, **result)


_STRUCT_SIDE = {
    "structure": {"type": "string", "description": "PDB/mmCIF text."},
    "file_id": {"type": "integer"},
    "job_id": {"type": "string", "description": "A job with a PDB/mmCIF output."},
    "path": {"type": "string", "description": "A workspace file."},
}


def _side(prefix: str) -> dict:
    return {f"{prefix}{key}": value for key, value in _STRUCT_SIDE.items()}


ANALYSIS_SPECS = [
    ToolSpec("align_sequences", "Pairwise sequence alignment (protein: BLOSUM62; DNA/RNA: match/mismatch), global or "
             "local: identity, similarity, gaps, coverage and the alignment text. Accepts raw sequences or FASTA.",
             _schema({"a": {"type": "string"}, "b": {"type": "string"},
                      "mode": {"type": "string", "enum": ["global", "local"]},
                      "seq_type": {"type": "string", "enum": ["auto", "protein", "dna", "rna"]}}, ["a", "b"]),
             align_sequences, "Bio"),
    ToolSpec("structure_compare", "Superpose two protein structures on CA atoms (Kabsch) after pairing residues by "
             "sequence alignment (or residue number): CA RMSD, approximate TM-score and GDT_TS, largest deviations. "
             "Each side: ref_*/mobile_* structure text, file_id, job_id or workspace path; optional chains.",
             _schema({**_side("ref_"), **_side("mobile_"), "ref_chain": {"type": "string"},
                      "mobile_chain": {"type": "string"},
                      "align_by": {"type": "string", "enum": ["sequence", "resnum"]}}),
             structure_compare, "Bio"),
    ToolSpec("structure_contacts", "Contacts in a structure: ligand–protein (pocket residues, H-bond candidates, "
             "clashes) or chain–chain interface, within cutoff_A (default 4 Å). Without ligand/chains the first "
             "non-solvent ligand, else the first two chains, are used. Defaults to the open structure.",
             _schema({**_STRUCT_SIDE, "ligand": {"type": "string", "description": "Ligand residue name, e.g. ATP."},
                      "chain_a": {"type": "string"}, "chain_b": {"type": "string"},
                      "cutoff_A": {"type": "number"}}),
             structure_contacts, "Bio"),
    ToolSpec("molecule_similarity", "Morgan-fingerprint Tanimoto similarity for SMILES: rank against a query, or a "
             "similarity matrix / nearest neighbours / diversity for a set; optional SMARTS substructure filter.",
             _schema({"smiles": {"type": "array", "items": {"type": "string"}}, "query": {"type": "string"},
                      "smarts": {"type": "string"}, "radius": {"type": "integer"}}, ["smiles"]),
             molecule_similarity, "Bio"),
]
