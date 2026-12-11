"""MCP server for RDKit: ``python -m phonos_mcp.rdkit_server``.

Molecules come in as SMILES (a list, or text with one per line; ``SMILES name`` is understood) or as
SDF/MOL text, and results are keyed by the input position, so a list of 1000 compounds stays traceable.
"""

from __future__ import annotations

import functools
import math

from .server import Server, ToolFailure, obj, real, sig, strings, whole

server = Server("phonos-rdkit", "1.0", (
    "Cheminformatics with RDKit. Pass molecules as SMILES lists; unreadable entries are reported under "
    "'invalid' and never silently dropped. Scores such as QED or SA score are computed estimates, not measurements."))

SMILES = {"type": "array", "items": {"type": "string"},
          "description": "SMILES, optionally followed by a space and a name."}
ONE = {"type": "string", "description": "One SMILES."}
FP = {"type": "string", "enum": ["morgan", "feature", "rdkit", "maccs", "atompair", "torsion"],
      "description": "Fingerprint (default morgan, radius 2, 2048 bits)."}


@functools.lru_cache(maxsize=1)
def _quiet():
    """RDKit prints a line per unreadable molecule; the results say it already."""
    from rdkit import RDLogger

    RDLogger.DisableLog("rdApp.*")
    return True


def _mol(text: str, *, name: str = "smiles"):
    _quiet()
    from rdkit import Chem

    raw = str(text or "").strip()
    mol = Chem.MolFromSmiles(raw.split()[0]) if raw else None
    if mol is None or mol.GetNumAtoms() == 0:
        raise ToolFailure(f"{name}: RDKit cannot read {raw[:120]!r} as SMILES{_why(raw)}.")
    return mol


def _why(raw: str) -> str:
    """RDKit's own reason for an unreadable SMILES (valence, ring closure, kekulisation)."""
    from rdkit import Chem

    mol = Chem.MolFromSmiles(raw.split()[0], sanitize=False) if raw.split() else None
    if mol is None:
        return " (syntax)"
    problems = Chem.DetectChemistryProblems(mol)
    return f" ({problems[0].Message()})" if problems else ""


def _many(value, *, limit: int = 5000, minimum: int = 1):
    """``([(index, label, mol)], invalid)`` for a SMILES list."""
    good, bad = [], []
    for index, entry in enumerate(strings(value, "smiles", limit=limit)):
        parts = entry.split(None, 1)
        try:
            good.append((index, parts[1].strip() if len(parts) > 1 else "", _mol(parts[0])))
        except ToolFailure as exc:
            bad.append({"index": index, "input": entry[:120], "error": str(exc)[:200]})
    if len(good) < minimum:
        detail = f" First problem: {bad[0]['error']}" if bad else ""
        raise ToolFailure(f"At least {minimum} readable molecule(s) needed, got {len(good)}.{detail}")
    return good, bad


def _smi(mol) -> str:
    from rdkit import Chem

    return Chem.MolToSmiles(mol)


def _query(smarts: str, name: str = "smarts"):
    _quiet()
    from rdkit import Chem

    query = Chem.MolFromSmarts(str(smarts or ""))
    if query is None or query.GetNumAtoms() == 0:
        raise ToolFailure(f"{name}: {smarts!r} is not a valid SMARTS pattern.")
    return query


def _fingerprinter(kind: str, radius: int = 2, bits: int = 2048):
    from rdkit.Chem import MACCSkeys, rdFingerprintGenerator as gen

    kind = str(kind or "morgan").lower()
    if kind == "maccs":
        return MACCSkeys.GenMACCSKeys
    if kind == "morgan":
        made = gen.GetMorganGenerator(radius=radius, fpSize=bits)
    elif kind == "feature":
        made = gen.GetMorganGenerator(radius=radius, fpSize=bits,
                                      atomInvariantsGenerator=gen.GetMorganFeatureAtomInvGen())
    elif kind == "rdkit":
        made = gen.GetRDKitFPGenerator(fpSize=bits)
    elif kind == "atompair":
        made = gen.GetAtomPairGenerator(fpSize=bits)
    elif kind == "torsion":
        made = gen.GetTopologicalTorsionGenerator(fpSize=bits)
    else:
        raise ToolFailure("fingerprint must be morgan, feature, rdkit, maccs, atompair or torsion.")
    return made.GetFingerprint


def _sa_score(mol) -> float | None:
    """Ertl's synthetic accessibility score (1 easy … 10 hard) from RDKit's contrib folder."""
    try:
        import os
        import sys

        from rdkit.Chem import RDConfig

        folder = os.path.join(RDConfig.RDContribDir, "SA_Score")
        if folder not in sys.path:
            sys.path.append(folder)
        import sascorer

        return round(float(sascorer.calculateScore(mol)), 2)
    except Exception:  # noqa: BLE001 - some wheels ship without contrib
        return None


# ---------------------------------------------------------------------------
# molecules
# ---------------------------------------------------------------------------
@server.tool("inspect", "Check molecules and return their identity: canonical SMILES, InChIKey, formula, mass, charge, "
             "stereo centres (which are unassigned), fragments, and the reason when a SMILES is unreadable.",
             obj({"smiles": SMILES, "inchi": {"type": "boolean", "description": "Also return full InChI."}},
                 ["smiles"]), group="molecules")
def inspect(args: dict) -> dict:
    from rdkit import Chem
    from rdkit.Chem import Descriptors, rdMolDescriptors

    mols, bad = _many(args["smiles"], limit=1000)
    rows = []
    for index, label, mol in mols:
        centres = Chem.FindMolChiralCenters(mol, includeUnassigned=True, useLegacyImplementation=False)
        row = {"index": index, "name": label or None, "smiles": _smi(mol), "inchikey": Chem.MolToInchiKey(mol) or None,
               "formula": rdMolDescriptors.CalcMolFormula(mol), "mol_wt": round(Descriptors.MolWt(mol), 3),
               "exact_mass": round(Descriptors.ExactMolWt(mol), 5), "charge": Chem.GetFormalCharge(mol),
               "heavy_atoms": mol.GetNumHeavyAtoms(),
               "stereo_centres": {"assigned": sum(1 for _a, t in centres if t != "?"),
                                  "unassigned_atoms": [a for a, t in centres if t == "?"]},
               "fragments": len(Chem.GetMolFrags(mol))}
        if args.get("inchi"):
            row["inchi"] = Chem.MolToInchi(mol)
        rows.append(row)
    seen: dict[str, list[int]] = {}
    for row in rows:
        seen.setdefault(row["smiles"], []).append(row["index"])
    duplicates = [v for v in seen.values() if len(v) > 1]
    return {"summary": f"{len(rows)} readable, {len(bad)} unreadable, {len(duplicates)} duplicate group(s).",
            "rows": rows, "invalid": bad, "duplicates": duplicates[:50]}


_DRUG_LIKE = ("MolWt", "MolLogP", "TPSA", "NumHDonors", "NumHAcceptors", "NumRotatableBonds", "RingCount",
              "NumAromaticRings", "FractionCSP3", "HeavyAtomCount")


@server.tool("descriptors", "Molecular descriptors. Default: the drug-likeness set (MW, logP, TPSA, HBD/HBA, rotatable "
             "bonds, rings, Fsp3, QED, SA score) with Lipinski, Veber, Ghose and Egan rules. which=[names] selects any "
             "of RDKit's ~210 descriptors, which=['all'] returns all of them, which=['?'] lists the names.",
             obj({"smiles": SMILES, "which": {"type": "array", "items": {"type": "string"}}}, ["smiles"]),
             group="molecules")
def descriptors(args: dict) -> dict:
    from rdkit.Chem import QED, Crippen, Descriptors

    table = dict(Descriptors.descList)
    wanted = strings(args.get("which"), "which", required=False)
    if wanted == ["?"]:
        return {"summary": f"{len(table)} descriptors.", "descriptors": sorted(table)}
    mols, bad = _many(args["smiles"], limit=5000 if wanted != ["all"] else 200)
    default = not wanted
    names = list(_DRUG_LIKE) if default else (sorted(table) if wanted == ["all"] else wanted)
    lookup = {name.lower(): name for name in table}
    unknown = [n for n in names if n.lower() not in lookup]
    if unknown:
        import difflib

        close = difflib.get_close_matches(unknown[0], list(table), n=4, cutoff=0.4)
        raise ToolFailure(f"Unknown descriptor(s): {', '.join(unknown[:5])}. Did you mean {', '.join(close) or '…'}? "
                          "which=['?'] lists all names.")
    names = [lookup[n.lower()] for n in names]
    rows = []
    for index, label, mol in mols:
        row = {"index": index, "name": label or None, "smiles": _smi(mol)}
        for name in names:
            row[name] = sig(table[name](mol))
        if default:
            mw, logp, tpsa = row["MolWt"], row["MolLogP"], row["TPSA"]
            hbd, hba, rot = row["NumHDonors"], row["NumHAcceptors"], row["NumRotatableBonds"]
            atoms, refractivity = mol.GetNumAtoms(), Crippen.MolMR(mol)
            row.update({
                "QED": round(QED.qed(mol), 3), "SA_score": _sa_score(mol),
                "lipinski_violations": sum((mw > 500, logp > 5, hbd > 5, hba > 10)),
                "veber": rot <= 10 and tpsa <= 140,
                "ghose": 160 <= mw <= 480 and -0.4 <= logp <= 5.6 and 40 <= refractivity <= 130 and
                20 <= atoms + sum(a.GetTotalNumHs() for a in mol.GetAtoms()) <= 70,
                "egan": tpsa <= 131.6 and logp <= 5.88})
        rows.append(row)
    return {"summary": f"{len(names)} descriptor(s) for {len(rows)} molecule(s); {len(bad)} unreadable.",
            "rows": rows, "invalid": bad}


@server.tool("draw", "Draw molecules as a picture (one, or a grid of up to 40) with legends. highlight_smarts marks a "
             "substructure; atom_indices=true prints atom numbers for use in other tools; align_smarts orients all "
             "molecules on a common core.",
             obj({"smiles": SMILES, "legends": {"type": "array", "items": {"type": "string"}},
                  "highlight_smarts": {"type": "string"}, "align_smarts": {"type": "string"},
                  "atom_indices": {"type": "boolean"}, "per_row": {"type": "integer"},
                  "size": {"type": "integer", "description": "Pixels per molecule (150-900)."}}, ["smiles"]),
             group="molecules")
def draw(args: dict) -> dict:
    from rdkit import Chem
    from rdkit.Chem import AllChem
    from rdkit.Chem.Draw import rdMolDraw2D

    mols, bad = _many(args["smiles"], limit=40)
    legends = strings(args.get("legends"), "legends", required=False)
    count = len(mols)
    per_row = whole(args.get("per_row"), "per_row", min(4, count), 1, 8)
    size = whole(args.get("size"), "size", 600 if count == 1 else 300, 150, 900)
    rows = math.ceil(count / per_row)
    if per_row * size * rows * size > 30_000_000:
        size = int(math.sqrt(30_000_000 / (per_row * rows)))
    highlight = _query(args["highlight_smarts"], "highlight_smarts") if args.get("highlight_smarts") else None
    template = None
    if args.get("align_smarts"):
        template = _query(args["align_smarts"], "align_smarts")
        AllChem.Compute2DCoords(template)
    drawer = rdMolDraw2D.MolDraw2DCairo(per_row * size, rows * size, size, size)
    drawer.drawOptions().addAtomIndices = bool(args.get("atom_indices"))
    drawer.drawOptions().legendFontSize = max(14, size // 18)
    ready, marks, names = [], [], []
    for position, (index, label, mol) in enumerate(mols):
        AllChem.Compute2DCoords(mol)
        if template is not None and mol.HasSubstructMatch(template):
            AllChem.GenerateDepictionMatching2DStructure(mol, template)
        ready.append(rdMolDraw2D.PrepareMolForDrawing(mol))
        marks.append(sorted({a for m in mol.GetSubstructMatches(highlight) for a in m}) if highlight else [])
        names.append(legends[index] if index < len(legends) else (label or (f"#{index}" if count > 1 else "")))
    drawer.DrawMolecules(ready, highlightAtoms=marks if highlight else None, legends=names)
    drawer.FinishDrawing()
    matched = sum(1 for m in marks if m)
    return {"summary": f"Drew {count} molecule(s)" + (f"; {matched} contain the highlighted pattern" if highlight else "")
            + ".", "smiles": [_smi(m) for _i, _l, m in mols], "invalid": bad, "_images": [drawer.GetDrawingText()]}


@server.tool("standardize", "Clean molecules for a dataset: strip salts and solvents, neutralise charges, normalise "
             "groups, canonical tautomer (optional), remove isotopes/stereo (optional); reports what changed and which "
             "inputs become the same compound.",
             obj({"smiles": SMILES, "tautomer": {"type": "boolean"}, "remove_stereo": {"type": "boolean"},
                  "remove_isotopes": {"type": "boolean"}}, ["smiles"]), group="molecules")
def standardize(args: dict) -> dict:
    from rdkit import Chem
    from rdkit.Chem.MolStandardize import rdMolStandardize as std

    mols, bad = _many(args["smiles"], limit=2000)
    uncharger, tautomers = std.Uncharger(), std.TautomerEnumerator()
    rows = []
    for index, label, mol in mols:
        before = _smi(mol)
        try:
            clean = uncharger.uncharge(std.FragmentParent(std.Cleanup(mol)))
            if args.get("tautomer"):
                clean = tautomers.Canonicalize(clean)
            if args.get("remove_isotopes"):
                for atom in clean.GetAtoms():
                    atom.SetIsotope(0)
            if args.get("remove_stereo"):
                Chem.RemoveStereochemistry(clean)
            after = _smi(clean)
        except Exception as exc:  # noqa: BLE001
            bad.append({"index": index, "input": before, "error": str(exc)[:200]})
            continue
        rows.append({"index": index, "name": label or None, "input": before, "smiles": after,
                     "changed": after != before})
    groups: dict[str, list[int]] = {}
    for row in rows:
        groups.setdefault(row["smiles"], []).append(row["index"])
    same = [{"smiles": k, "indices": v} for k, v in groups.items() if len(v) > 1]
    return {"summary": f"{len(rows)} standardised, {sum(r['changed'] for r in rows)} changed, {len(groups)} unique "
                       f"compound(s), {len(bad)} failed.", "rows": rows, "duplicates": same, "invalid": bad}


@server.tool("enumerate", "Enumerate the stereoisomers, tautomers or resonance forms of one molecule.",
             obj({"smiles": ONE, "kind": {"type": "string", "enum": ["stereoisomers", "tautomers", "resonance"]},
                  "max": {"type": "integer"}}, ["smiles"]), group="molecules")
def enumerate_forms(args: dict) -> dict:
    from rdkit import Chem
    from rdkit.Chem import EnumerateStereoisomers as iso
    from rdkit.Chem.MolStandardize import rdMolStandardize as std

    mol = _mol(args["smiles"])
    kind = str(args.get("kind") or "stereoisomers")
    top = whole(args.get("max"), "max", 64, 1, 512)
    extra: dict = {}
    if kind == "stereoisomers":
        options = iso.StereoEnumerationOptions(unique=True, onlyUnassigned=True, maxIsomers=top)
        total = iso.GetStereoisomerCount(mol, options=options)
        forms = [_smi(m) for m in iso.EnumerateStereoisomers(mol, options=options)]
        extra["possible"] = int(total)
    elif kind == "tautomers":
        enumerator = std.TautomerEnumerator()
        enumerator.SetMaxTautomers(top)
        found = enumerator.Enumerate(mol)
        forms = [_smi(m) for m in found]
        extra["canonical"] = _smi(enumerator.Canonicalize(mol))
    elif kind == "resonance":
        forms = [Chem.MolToSmiles(m, kekuleSmiles=True) for m in Chem.ResonanceMolSupplier(mol, Chem.KEKULE_ALL, top) if m]
    else:
        raise ToolFailure("kind must be stereoisomers, tautomers or resonance.")
    forms = list(dict.fromkeys(forms))
    return {"summary": f"{len(forms)} {kind}.", "smiles": forms, **extra}


@server.tool("convert", "Convert one molecule or a file's text between smiles, sdf/mol, inchi, smarts, pdb and xyz. 3D "
             "output formats (pdb, xyz, sdf with 3d=true) get an embedded conformer when the input has none.",
             obj({"data": {"type": "string", "description": "SMILES, InChI, MOL/SDF or PDB text."},
                  "from": {"type": "string", "enum": ["auto", "smiles", "inchi", "sdf", "mol", "pdb"]},
                  "to": {"type": "string", "enum": ["smiles", "sdf", "inchi", "inchikey", "smarts", "pdb", "xyz"]},
                  "3d": {"type": "boolean"}}, ["data", "to"]), group="molecules")
def convert(args: dict) -> dict:
    from rdkit import Chem

    mol = _any_mol(str(args["data"]), str(args.get("from") or "auto"))
    target = str(args["to"]).lower()
    if target in ("pdb", "xyz") or (target in ("sdf", "mol") and args.get("3d")):
        if not mol.GetNumConformers() or not mol.GetConformer().Is3D():
            mol, _energies = _embed(mol, 1)
    writers = {
        "smiles": lambda m: _smi(Chem.RemoveHs(m)), "inchi": Chem.MolToInchi, "inchikey": Chem.MolToInchiKey, "smarts": Chem.MolToSmarts,
        "sdf": lambda m: Chem.MolToMolBlock(m) + "$$$$\n", "mol": Chem.MolToMolBlock, "pdb": Chem.MolToPDBBlock,
        "xyz": Chem.MolToXYZBlock}
    if target not in writers:
        raise ToolFailure("to must be smiles, sdf, inchi, inchikey, smarts, pdb or xyz.")
    text = writers[target](mol)
    return {"summary": f"Converted to {target} ({mol.GetNumAtoms()} atoms).", "format": target, "text": text}


def _any_mol(text: str, kind: str = "auto"):
    _quiet()
    from rdkit import Chem

    raw = text.strip("\n")
    if kind == "auto":
        head = raw.lstrip()
        if head.startswith("InChI="):
            kind = "inchi"
        elif "V2000" in raw or "V3000" in raw:
            kind = "sdf"
        elif head.startswith(("HEADER", "ATOM", "HETATM", "REMARK", "COMPND", "MODEL")):
            kind = "pdb"
        else:
            kind = "smiles"
    if kind == "smiles":
        return _mol(raw)
    if kind == "inchi":
        mol = Chem.MolFromInchi(raw.strip())
    elif kind in ("sdf", "mol"):
        mol = Chem.MolFromMolBlock(raw.split("$$$$")[0], removeHs=False)
    elif kind == "pdb":
        mol = Chem.MolFromPDBBlock(raw, removeHs=False)
    else:
        raise ToolFailure("from must be smiles, inchi, sdf, mol or pdb.")
    if mol is None:
        raise ToolFailure(f"RDKit cannot read the data as {kind}.")
    return mol


@server.tool("read_sdf", "Read an SD file's text into a table: canonical SMILES plus its data fields per record "
             "(library files, docking output with scores). fields limits the columns.",
             obj({"sdf": {"type": "string"}, "fields": {"type": "array", "items": {"type": "string"}},
                  "limit": {"type": "integer"}}, ["sdf"]), group="molecules")
def read_sdf(args: dict) -> dict:
    _quiet()
    from rdkit import Chem

    fields = set(strings(args.get("fields"), "fields", required=False))
    limit = whole(args.get("limit"), "limit", 1000, 1, 20000)
    supplier = Chem.SDMolSupplier()
    supplier.SetData(str(args["sdf"]), sanitize=True, removeHs=True)
    rows, bad, columns = [], [], []
    for index, mol in enumerate(supplier):
        if index >= limit:
            break
        if mol is None:
            bad.append({"index": index, "error": "unreadable record"})
            continue
        props = {k: v for k, v in mol.GetPropsAsDict().items() if not fields or k in fields}
        columns += [k for k in props if k not in columns]
        title = mol.GetProp("_Name") if mol.HasProp("_Name") else ""
        rows.append({"index": index, "name": title or None, "smiles": _smi(mol), **props})
    total = len(supplier)
    return {"summary": f"{len(rows)} of {total} record(s) read, {len(bad)} unreadable; fields: "
                       f"{', '.join(columns[:20]) or 'none'}.", "records": total, "columns": columns, "rows": rows,
            "invalid": bad}


# ---------------------------------------------------------------------------
# libraries (sets of molecules)
# ---------------------------------------------------------------------------
@server.tool("similarity", "Similarity search or matrix. With query: rank the list by similarity to it. Without: the "
             "pairwise matrix (up to 60) or, for larger sets, its statistics and the closest pairs.",
             obj({"smiles": SMILES, "query": ONE, "fingerprint": FP,
                  "metric": {"type": "string", "enum": ["tanimoto", "dice", "cosine", "tversky"]},
                  "radius": {"type": "integer"}, "top": {"type": "integer"},
                  "threshold": {"type": "number"}}, ["smiles"]), group="libraries")
def similarity(args: dict) -> dict:
    from rdkit import DataStructs

    mols, bad = _many(args["smiles"], limit=5000)
    radius = whole(args.get("radius"), "radius", 2, 1, 6)
    fp = _fingerprinter(args.get("fingerprint"), radius)
    metric = str(args.get("metric") or "tanimoto").lower()
    bulk = {"tanimoto": DataStructs.BulkTanimotoSimilarity, "dice": DataStructs.BulkDiceSimilarity,
            "cosine": DataStructs.BulkCosineSimilarity,
            "tversky": lambda a, b: DataStructs.BulkTverskySimilarity(a, b, 0.9, 0.1)}.get(metric)
    if bulk is None:
        raise ToolFailure("metric must be tanimoto, dice, cosine or tversky.")
    prints = [fp(m) for _i, _l, m in mols]
    threshold = real(args.get("threshold"), "threshold")
    top = whole(args.get("top"), "top", 50, 1, 1000)
    if args.get("query"):
        scores = bulk(fp(_mol(args["query"], name="query")), prints)
        ranked = sorted(zip(scores, mols), key=lambda item: -item[0])
        rows = [{"index": i, "name": label or None, "smiles": _smi(m), "similarity": round(s, 4)}
                for s, (i, label, m) in ranked if threshold is None or s >= threshold]
        return {"summary": f"Best {metric} {rows[0]['similarity'] if rows else 'none'}; {len(rows)} hit(s) of {len(mols)}"
                + (f" at ≥ {threshold}" if threshold is not None else "") + ".", "rows": rows[:top], "invalid": bad}
    if len(mols) < 2:
        raise ToolFailure("A matrix needs at least two molecules (or pass query).")
    if len(mols) > 2000:
        raise ToolFailure("A matrix is limited to 2000 molecules; use cluster or diversity_pick for larger sets.")
    closest, total, count = [], 0.0, 0
    matrix = [[1.0] * len(mols) for _ in mols] if len(mols) <= 60 else None
    for a in range(1, len(mols)):
        for b, score in enumerate(bulk(prints[a], prints[:a])):
            total += score
            count += 1
            if matrix is not None:
                matrix[a][b] = matrix[b][a] = round(score, 3)
            closest.append((score, b, a))
    closest.sort(reverse=True)
    rows = [{"a": mols[b][0], "b": mols[a][0], "similarity": round(s, 4)} for s, b, a in closest[:top]
            if threshold is None or s >= threshold]
    out = {"summary": f"Mean pairwise {metric} {total / count:.3f} over {count} pairs (internal diversity "
                      f"{1 - total / count:.3f}).", "mean": round(total / count, 4), "closest_pairs": rows, "invalid": bad}
    if matrix is not None:
        out["indices"] = [m[0] for m in mols]
        out["matrix"] = matrix
    return out


@server.tool("cluster", "Group molecules by fingerprint similarity (Butina). Returns each cluster's centre and members; "
             "cutoff is the Tanimoto distance (0.35 = members ≥ 0.65 similar).",
             obj({"smiles": SMILES, "cutoff": {"type": "number"}, "fingerprint": FP}, ["smiles"]), group="libraries")
def cluster(args: dict) -> dict:
    from rdkit import DataStructs
    from rdkit.ML.Cluster import Butina

    mols, bad = _many(args["smiles"], limit=3000, minimum=2)
    cutoff = real(args.get("cutoff"), "cutoff", 0.35)
    if not 0 < cutoff < 1:
        raise ToolFailure("cutoff must lie between 0 and 1.")
    fp = _fingerprinter(args.get("fingerprint"))
    prints = [fp(m) for _i, _l, m in mols]
    distances = []
    for a in range(1, len(prints)):
        distances.extend(1 - s for s in DataStructs.BulkTanimotoSimilarity(prints[a], prints[:a]))
    groups = Butina.ClusterData(distances, len(prints), cutoff, isDistData=True, reordering=True)
    rows = [{"cluster": n, "size": len(g), "centre_index": mols[g[0]][0], "centre": _smi(mols[g[0]][2]),
             "members": [mols[m][0] for m in g]} for n, g in enumerate(groups)]
    singles = sum(1 for g in groups if len(g) == 1)
    return {"summary": f"{len(groups)} clusters from {len(mols)} molecules at distance {cutoff}; largest "
                       f"{rows[0]['size']}, {singles} singletons.", "rows": rows, "invalid": bad}


@server.tool("diversity_pick", "Pick the n most diverse molecules (MaxMin on Morgan fingerprints), optionally starting "
             "from molecules already chosen.",
             obj({"smiles": SMILES, "n": {"type": "integer"},
                  "start_indices": {"type": "array", "items": {"type": "integer"}}}, ["smiles", "n"]), group="libraries")
def diversity_pick(args: dict) -> dict:
    from rdkit.SimDivFilters.rdSimDivPickers import MaxMinPicker

    mols, bad = _many(args["smiles"], limit=5000, minimum=2)
    n = whole(args["n"], "n", 10, 1, len(mols))
    position = {m[0]: p for p, m in enumerate(mols)}
    start = [position[i] for i in (args.get("start_indices") or []) if i in position]
    fp = _fingerprinter("morgan")
    picked = list(MaxMinPicker().LazyBitVectorPick([fp(m) for _i, _l, m in mols], len(mols), max(n, len(start)),
                                                   start, seed=42))
    rows = [{"index": mols[p][0], "name": mols[p][1] or None, "smiles": _smi(mols[p][2])} for p in picked]
    return {"summary": f"Picked {len(rows)} of {len(mols)}.", "rows": rows, "invalid": bad}


@server.tool("scaffolds", "Bemis–Murcko scaffolds of a set with counts (generic=true: also drop atom types), to see "
             "which chemotypes dominate. With values (activities) also the mean per scaffold.",
             obj({"smiles": SMILES, "generic": {"type": "boolean"},
                  "values": {"type": "array", "items": {"type": "number"}}}, ["smiles"]), group="libraries")
def scaffolds(args: dict) -> dict:
    from rdkit.Chem.Scaffolds import MurckoScaffold

    mols, bad = _many(args["smiles"])
    values = args.get("values") or []
    groups: dict[str, list[int]] = {}
    for index, _label, mol in mols:
        core = MurckoScaffold.GetScaffoldForMol(mol)
        if args.get("generic"):
            core = MurckoScaffold.GetScaffoldForMol(MurckoScaffold.MakeScaffoldGeneric(core))
        groups.setdefault(_smi(core) or "(acyclic)", []).append(index)
    rows = []
    for core, members in sorted(groups.items(), key=lambda item: -len(item[1])):
        row = {"scaffold": core, "count": len(members), "members": members[:200]}
        own = [float(values[i]) for i in members if i < len(values) and values[i] is not None]
        if own:
            row["mean_value"], row["best_value"] = sig(sum(own) / len(own)), sig(max(own))
        rows.append(row)
    return {"summary": f"{len(groups)} scaffolds in {len(mols)} molecules; the most common covers {rows[0]['count']}.",
            "rows": rows, "invalid": bad}


@server.tool("substructure", "Find a SMARTS (or SMILES) pattern in molecules: matching atoms per molecule, counts, and "
             "which do not match. Use for filtering a library or locating a functional group.",
             obj({"smiles": SMILES, "smarts": {"type": "string"}, "use_chirality": {"type": "boolean"}},
                 ["smiles", "smarts"]), group="libraries")
def substructure(args: dict) -> dict:
    query = _query(args["smarts"])
    mols, bad = _many(args["smiles"])
    rows, misses = [], []
    for index, label, mol in mols:
        hits = mol.GetSubstructMatches(query, useChirality=bool(args.get("use_chirality")), maxMatches=100)
        if hits:
            rows.append({"index": index, "name": label or None, "smiles": _smi(mol), "count": len(hits),
                         "atoms": [list(h) for h in hits[:10]]})
        else:
            misses.append(index)
    return {"summary": f"{len(rows)} of {len(mols)} molecules contain the pattern.", "rows": rows,
            "not_matching": misses[:2000], "invalid": bad}


@server.tool("filter", "Filter a library by descriptor ranges and required/forbidden substructures, with the reason for "
             "each rejection. ranges example: {\"MolWt\": [250, 500], \"MolLogP\": [null, 4], \"QED\": [0.5, null]}.",
             obj({"smiles": SMILES, "ranges": {"type": "object"},
                  "require_smarts": {"type": "array", "items": {"type": "string"}},
                  "forbid_smarts": {"type": "array", "items": {"type": "string"}},
                  "no_pains": {"type": "boolean"}}, ["smiles"]), group="libraries")
def filter_library(args: dict) -> dict:
    from rdkit.Chem import QED, Descriptors

    table = {name.lower(): (name, fn) for name, fn in Descriptors.descList}
    table["qed"] = ("QED", QED.qed)
    table["sa_score"] = ("SA_score", _sa_score)
    rules = []
    for name, bounds in (args.get("ranges") or {}).items():
        if str(name).lower() not in table:
            raise ToolFailure(f"Unknown descriptor {name!r} in ranges.")
        if not isinstance(bounds, (list, tuple)) or len(bounds) != 2:
            raise ToolFailure(f"ranges[{name!r}] must be [min, max] (null = open).")
        rules.append((*table[str(name).lower()], real(bounds[0], name), real(bounds[1], name)))
    need = [(s, _query(s)) for s in strings(args.get("require_smarts"), "require_smarts", required=False)]
    ban = [(s, _query(s)) for s in strings(args.get("forbid_smarts"), "forbid_smarts", required=False)]
    pains = _catalog(["PAINS"]) if args.get("no_pains") else None
    if not (rules or need or ban or pains):
        raise ToolFailure("Pass ranges, require_smarts, forbid_smarts or no_pains.")
    mols, bad = _many(args["smiles"])
    kept, dropped = [], []
    for index, label, mol in mols:
        reasons, values = [], {}
        for name, fn, low, high in rules:
            value = fn(mol)
            values[name] = sig(value)
            if value is None or (low is not None and value < low) or (high is not None and value > high):
                reasons.append(f"{name}={values[name]}")
        reasons += [f"lacks {s}" for s, q in need if not mol.HasSubstructMatch(q)]
        reasons += [f"has {s}" for s, q in ban if mol.HasSubstructMatch(q)]
        if pains is not None and pains.HasMatch(mol):
            reasons.append("PAINS " + pains.GetFirstMatch(mol).GetDescription())
        row = {"index": index, "name": label or None, "smiles": _smi(mol)}
        (dropped.append({**row, "reasons": reasons}) if reasons else kept.append({**row, **values}))
    return {"summary": f"{len(kept)} of {len(mols)} molecules pass; {len(dropped)} rejected.", "rows": kept,
            "rejected": dropped, "invalid": bad}


_CATALOGS = ("PAINS", "PAINS_A", "PAINS_B", "PAINS_C", "BRENK", "NIH", "ZINC", "CHEMBL", "ALL")


def _catalog(names: list[str]):
    from rdkit.Chem.FilterCatalog import FilterCatalog, FilterCatalogParams

    params = FilterCatalogParams()
    for name in names:
        if name.upper() not in _CATALOGS:
            raise ToolFailure(f"Unknown catalog {name!r}. Choose from {', '.join(_CATALOGS)}.")
        params.AddCatalog(getattr(FilterCatalogParams.FilterCatalogs, name.upper()))
    return FilterCatalog(params)


@server.tool("alerts", "Structural alerts: PAINS (assay interference), BRENK (toxic/reactive/unstable groups), NIH, "
             "ZINC, CHEMBL. A hit is a reason to look closer, not proof of a problem.",
             obj({"smiles": SMILES, "catalogs": {"type": "array", "items": {"type": "string"},
                                                 "description": "Default PAINS and BRENK."}}, ["smiles"]),
             group="libraries")
def alerts(args: dict) -> dict:
    names = strings(args.get("catalogs"), "catalogs", required=False) or ["PAINS", "BRENK"]
    catalogs = [(n.upper(), _catalog([n])) for n in names]
    mols, bad = _many(args["smiles"])
    rows, clean = [], []
    for index, label, mol in mols:
        found = [{"catalog": n, "alert": e.GetDescription()} for n, c in catalogs for e in c.GetMatches(mol)]
        (rows.append({"index": index, "name": label or None, "smiles": _smi(mol), "alerts": found})
         if found else clean.append(index))
    return {"summary": f"{len(rows)} of {len(mols)} molecules have alerts ({', '.join(n for n, _c in catalogs)}).",
            "rows": rows, "clean": clean, "invalid": bad}


@server.tool("common_core", "Maximum common substructure of a set (SMARTS), with how much of each molecule it covers. "
             "Use the result as the core for rgroups or align_smarts.",
             obj({"smiles": SMILES, "threshold": {"type": "number",
                                                  "description": "Share of molecules that must contain it (default 1)."},
                  "ring_matches_ring": {"type": "boolean"}}, ["smiles"]), group="sar")
def common_core(args: dict) -> dict:
    from rdkit.Chem import rdFMCS

    mols, bad = _many(args["smiles"], limit=200, minimum=2)
    share = real(args.get("threshold"), "threshold", 1.0)
    rings = args.get("ring_matches_ring", True) is not False
    found = rdFMCS.FindMCS([m for _i, _l, m in mols], threshold=min(1.0, max(0.1, share)), timeout=30,
                           ringMatchesRingOnly=rings, completeRingsOnly=rings)
    if not found.smartsString:
        return {"summary": "These molecules share no common substructure.", "smarts": None, "invalid": bad}
    core = _query(found.smartsString)
    rows = [{"index": i, "covered": round(found.numAtoms / m.GetNumHeavyAtoms(), 3)}
            for i, _l, m in mols if m.HasSubstructMatch(core)]
    return {"summary": f"Common core with {found.numAtoms} atoms and {found.numBonds} bonds in {len(rows)} of "
                       f"{len(mols)} molecules." + (" The search hit its 30 s limit; a larger core may exist."
                                                    if found.canceled else ""),
            "smarts": found.smartsString, "atoms": found.numAtoms, "bonds": found.numBonds, "rows": rows, "invalid": bad}


@server.tool("rgroups", "R-group decomposition of a series on a core (SMARTS or SMILES; label attachment points with "
             "[*:1] to fix the numbering). With values (activities) it also averages them per substituent.",
             obj({"smiles": SMILES, "core": {"type": "string"},
                  "values": {"type": "array", "items": {"type": "number"}}}, ["smiles", "core"]), group="sar")
def rgroups(args: dict) -> dict:
    from rdkit import Chem
    from rdkit.Chem import rdRGroupDecomposition as rgd

    core = Chem.MolFromSmiles(str(args["core"])) or _query(args["core"], "core")
    mols, bad = _many(args["smiles"], limit=2000)
    table, missed = rgd.RGroupDecompose([core], [m for _i, _l, m in mols], asSmiles=True, asRows=True)
    skipped = set(missed)
    kept = [entry for position, entry in enumerate(mols) if position not in skipped]
    values = args.get("values") or []
    rows, stats = [], {}
    for (index, label, _mol_), groups in zip(kept, table):
        row = {"index": index, "name": label or None, **groups}
        value = values[index] if index < len(values) else None
        if value is not None:
            row["value"] = float(value)
            for position, group in groups.items():
                if position != "Core":
                    stats.setdefault((position, group), []).append(float(value))
        rows.append(row)
    effect = [{"position": p, "group": g, "n": len(v), "mean_value": sig(sum(v) / len(v))}
              for (p, g), v in sorted(stats.items(), key=lambda item: (item[0][0], -sum(item[1]) / len(item[1])))]
    return {"summary": f"{len(rows)} of {len(mols)} molecules fit the core.", "rows": rows,
            "not_matching": [mols[p][0] for p in missed], "substituent_effects": effect, "invalid": bad}


@server.tool("matched_pairs", "Matched molecular pairs: molecules that differ by one substituent, with the "
             "transformation and, given values, the change in activity. Repeated transformations are averaged.",
             obj({"smiles": SMILES, "values": {"type": "array", "items": {"type": "number"}},
                  "max_change_atoms": {"type": "integer", "description": "Largest exchanged group (default 10)."}},
                 ["smiles"]), group="sar")
def matched_pairs(args: dict) -> dict:
    from rdkit import Chem
    from rdkit.Chem import rdMMPA

    mols, bad = _many(args["smiles"], limit=1000, minimum=2)
    values = args.get("values") or []
    biggest = whole(args.get("max_change_atoms"), "max_change_atoms", 10, 1, 30)

    def heavy(fragment: str) -> int:
        mol = Chem.MolFromSmiles(fragment)
        return sum(1 for a in mol.GetAtoms() if a.GetAtomicNum() > 1) if mol else 999

    index_by_core: dict[str, list[tuple[int, str]]] = {}
    for index, _label, mol in mols:
        for _core, chains in rdMMPA.FragmentMol(mol, maxCuts=1, resultsAsMols=False):
            parts = chains.split(".")
            if len(parts) != 2:
                continue
            for constant, variable in (parts, parts[::-1]):
                if heavy(variable) <= biggest and heavy(constant) > heavy(variable):
                    index_by_core.setdefault(constant, []).append((index, variable))
    pairs_found: dict[tuple[int, int], dict] = {}
    for constant, members in index_by_core.items():
        for a in range(len(members)):
            for b in range(a + 1, len(members)):
                (i, left), (j, right) = sorted((members[a], members[b]))
                if i == j or left == right:
                    continue
                size = heavy(left) + heavy(right)
                old = pairs_found.get((i, j))
                if old is None or size < old["_size"]:
                    row = {"a": i, "b": j, "from": left, "to": right, "constant": constant, "_size": size}
                    if i < len(values) and j < len(values) and values[i] is not None and values[j] is not None:
                        row["delta"] = sig(float(values[j]) - float(values[i]))
                    pairs_found[(i, j)] = row
    rows = [{k: v for k, v in row.items() if k != "_size"} for row in pairs_found.values()]
    transforms: dict[tuple[str, str], list[float]] = {}
    for row in rows:
        if row.get("delta") is not None:
            flip = row["from"] > row["to"]
            key = (row["to"], row["from"]) if flip else (row["from"], row["to"])
            transforms.setdefault(key, []).append(-row["delta"] if flip else row["delta"])
    repeated = [{"from": k[0], "to": k[1], "n": len(v), "mean_delta": sig(sum(v) / len(v)), "min": sig(min(v)),
                 "max": sig(max(v))} for k, v in sorted(transforms.items(), key=lambda item: -len(item[1]))]
    rows.sort(key=lambda r: -abs(r.get("delta") or 0))
    return {"summary": f"{len(rows)} matched pairs among {len(mols)} molecules.", "rows": rows[:2000],
            "transformations": repeated[:200], "invalid": bad}


@server.tool("fragment", "Cut molecules into synthetic building blocks (method brics or recap) and count the fragments.",
             obj({"smiles": SMILES, "method": {"type": "string", "enum": ["brics", "recap"]}}, ["smiles"]), group="sar")
def fragment(args: dict) -> dict:
    from rdkit.Chem import BRICS, Recap

    method = str(args.get("method") or "brics").lower()
    if method not in ("brics", "recap"):
        raise ToolFailure("method must be brics or recap.")
    mols, bad = _many(args["smiles"], limit=1000)
    counts: dict[str, int] = {}
    rows = []
    for index, label, mol in mols:
        parts = sorted(BRICS.BRICSDecompose(mol)) if method == "brics" else \
            sorted(Recap.RecapDecompose(mol).GetLeaves())
        for part in parts:
            counts[part] = counts.get(part, 0) + 1
        rows.append({"index": index, "name": label or None, "fragments": parts})
    common = [{"fragment": k, "count": v} for k, v in sorted(counts.items(), key=lambda item: -item[1])]
    return {"summary": f"{len(counts)} distinct {method.upper()} fragments from {len(mols)} molecules.", "rows": rows,
            "fragments": common[:500], "invalid": bad}


# ---------------------------------------------------------------------------
# reactions and 3D
# ---------------------------------------------------------------------------
@server.tool("react", "Run a reaction (reaction SMARTS) over reactant lists and return unique, sanitised products: a "
             "virtual combinatorial library. Example amide: [C:1](=[O:2])[OH].[N;!H0:3]>>[C:1](=[O:2])[N:3]",
             obj({"reaction": {"type": "string", "description": "Reaction SMARTS."},
                  "reactants": {"type": "array", "items": {"type": "array", "items": {"type": "string"}},
                                "description": "One SMILES list per reactant, in template order."},
                  "max_products": {"type": "integer"}}, ["reaction", "reactants"]), group="reactions")
def react(args: dict) -> dict:
    import itertools

    _quiet()
    from rdkit import Chem
    from rdkit.Chem import AllChem

    try:
        reaction = AllChem.ReactionFromSmarts(str(args["reaction"]))
        errors = reaction.Validate(silent=True)[1]
    except Exception as exc:  # noqa: BLE001
        raise ToolFailure(f"The reaction SMARTS is not valid: {exc}") from exc
    if errors:
        raise ToolFailure("The reaction SMARTS has errors (unmapped or inconsistent atoms).")
    reaction.Initialize()
    lists = args["reactants"] if isinstance(args["reactants"], list) else []
    if lists and all(isinstance(item, str) for item in lists):
        lists = [[item] for item in lists] if len(lists) == reaction.GetNumReactantTemplates() else [lists]
    if len(lists) != reaction.GetNumReactantTemplates():
        raise ToolFailure(f"The reaction has {reaction.GetNumReactantTemplates()} reactant(s); got {len(lists)} list(s).")
    sets, bad = [], []
    for position, entries in enumerate(lists):
        mols, invalid = _many(entries, limit=2000)
        bad += [{"reactant": position, **item} for item in invalid]
        sets.append(mols)
    top = whole(args.get("max_products"), "max_products", 1000, 1, 10000)
    rows, seen, tried, failed, truncated = [], set(), 0, 0, False
    for combination in itertools.product(*sets):
        tried += 1
        if len(rows) >= top or tried > 100_000:
            truncated = True
            break
        for products in reaction.RunReactants(tuple(m for _i, _l, m in combination), maxProducts=20):
            parts = []
            try:
                for product in products:
                    Chem.SanitizeMol(product)
                    parts.append(_smi(product))
            except Exception:  # noqa: BLE001 - an impossible product
                failed += 1
                continue
            key = ".".join(parts)
            if key not in seen:
                seen.add(key)
                rows.append({"product": key, "reactants": [c[0] for c in combination]})
    return {"summary": f"{len(rows)} unique product(s) from {tried} reactant combination(s)"
                       + ("; stopped at the limit" if truncated else "") + ".",
            "rows": rows[:top], "unsanitizable": failed, "truncated": truncated, "invalid": bad}


def _embed(mol, count: int, *, seed: int = 42, optimise: bool = True):
    """``(molecule with hydrogens and conformers, [(conformer id, energy)])``, lowest energy first."""
    from rdkit import Chem
    from rdkit.Chem import AllChem

    full = Chem.AddHs(mol)
    params = AllChem.ETKDGv3()
    params.randomSeed = seed
    params.pruneRmsThresh = 0.1 if count > 1 else -1.0
    ids = list(AllChem.EmbedMultipleConfs(full, count, params))
    if not ids:
        params.useRandomCoords = True
        ids = list(AllChem.EmbedMultipleConfs(full, count, params))
    if not ids:
        raise ToolFailure("RDKit could not generate a 3D conformer for this molecule.")
    energies = [(i, None) for i in ids]
    if optimise:
        if AllChem.MMFFHasAllMoleculeParams(full):
            results = AllChem.MMFFOptimizeMoleculeConfs(full, maxIters=1000)
        else:
            results = AllChem.UFFOptimizeMoleculeConfs(full, maxIters=1000)
        energies = sorted(((i, float(e)) for i, (_c, e) in zip(ids, results)), key=lambda item: item[1])
    return full, energies


def _distinct(full, energies, keep: int, *, rms: float = 0.3):
    """The lowest conformers that really differ: minimisation often brings several starts to one minimum."""
    from rdkit import Chem
    from rdkit.Chem import rdMolAlign

    heavy = Chem.RemoveHs(full)
    chosen: list[tuple[int, float]] = []
    for conf, energy in energies:
        if len(chosen) >= keep:
            break
        if all(abs(energy - other) > 2.0 or
               rdMolAlign.GetBestRMS(heavy, heavy, prbId=conf, refId=kept, maxMatches=1000) > rms
               for kept, other in chosen):
            chosen.append((conf, energy))
    return chosen


@server.tool("conformers", "Generate 3D conformers (ETKDGv3 + MMFF94/UFF) as SDF with relative energies and shape "
             "descriptors. Energies are gas-phase force-field values: compare conformers of one molecule only.",
             obj({"smiles": ONE, "n": {"type": "integer", "description": "Conformers to try (default 20, max 300)."},
                  "keep": {"type": "integer", "description": "Lowest-energy ones to return (default 5)."},
                  "name": {"type": "string"}}, ["smiles"]), group="3d")
def conformers(args: dict) -> dict:
    from rdkit import Chem
    from rdkit.Chem import Descriptors3D

    mol = _mol(args["smiles"])
    if mol.GetNumHeavyAtoms() > 150:
        raise ToolFailure("Conformer generation is limited to 150 heavy atoms.")
    full, energies = _embed(mol, whole(args.get("n"), "n", 20, 1, 300))
    keep = _distinct(full, energies, whole(args.get("keep"), "keep", 5, 1, 50))
    low = keep[0][1] or 0.0
    label = str(args.get("name") or "molecule")[:60]
    blocks, rows = [], []
    for rank, (conf, energy) in enumerate(keep, 1):
        full.SetProp("_Name", f"{label}_{rank}")
        blocks.append(Chem.MolToMolBlock(full, confId=conf) + f">  <RelativeEnergy>\n{energy - low:.3f}\n\n$$$$\n")
        rows.append({"rank": rank, "relative_energy_kcal_mol": round(energy - low, 3),
                     "radius_of_gyration": round(Descriptors3D.RadiusOfGyration(full, confId=conf), 3),
                     "NPR1": round(Descriptors3D.NPR1(full, confId=conf), 3),
                     "NPR2": round(Descriptors3D.NPR2(full, confId=conf), 3)})
    return {"summary": f"{len(energies)} conformers minimised; returned the {len(rows)} lowest that differ by > 0.3 Å "
                       f"(spread {rows[-1]['relative_energy_kcal_mol']} kcal/mol).", "rows": rows, "sdf": "".join(blocks)}


@server.tool("align_3d", "Align molecules in 3D onto a reference (Open3DAlign) and score shape overlap: scaffold hopping "
             "and pose comparison. Reference and probes may be SMILES (conformers are generated) or MOL/SDF text.",
             obj({"reference": {"type": "string"}, "probes": {"type": "array", "items": {"type": "string"}},
                  "n": {"type": "integer", "description": "Conformers per molecule (default 20)."}},
                 ["reference", "probes"]), group="3d")
def align_3d(args: dict) -> dict:
    from rdkit import Chem
    from rdkit.Chem import rdMolAlign, rdShapeHelpers

    count = whole(args.get("n"), "n", 20, 1, 100)

    def ready(text: str):
        mol = _any_mol(text)
        if mol.GetNumConformers() and mol.GetConformer().Is3D():
            return Chem.AddHs(mol, addCoords=True)
        return _embed(mol, count)[0]

    reference = ready(str(args["reference"]))
    probes = args["probes"] if isinstance(args["probes"], list) else [args["probes"]]
    if len(probes) > 50:
        raise ToolFailure("At most 50 probes per call.")
    rows, blocks = [], [Chem.MolToMolBlock(reference, confId=-1) + "$$$$\n"]
    for index, text in enumerate(probes):
        try:
            probe = ready(str(text))
        except ToolFailure as exc:
            rows.append({"index": index, "error": str(exc)})
            continue
        best = None
        for ref_conf in reference.GetConformers():
            for conf in probe.GetConformers():
                o3a = rdMolAlign.GetO3A(probe, reference, prbCid=conf.GetId(), refCid=ref_conf.GetId())
                rmsd = o3a.Align()
                shape = 1 - rdShapeHelpers.ShapeTanimotoDist(probe, reference, confId1=conf.GetId(),
                                                             confId2=ref_conf.GetId())
                if best is None or shape > best[0]:
                    best = (shape, rmsd, o3a.Score(), Chem.MolToMolBlock(probe, confId=conf.GetId()), ref_conf.GetId())
        rows.append({"index": index, "smiles": _smi(Chem.RemoveHs(probe)), "shape_tanimoto": round(best[0], 3),
                     "rmsd": round(best[1], 3), "o3a_score": round(best[2], 1)})
        blocks.append(best[3] + "$$$$\n")
    return {"summary": f"Aligned {sum('error' not in r for r in rows)} molecule(s); best shape Tanimoto "
                       f"{max((r.get('shape_tanimoto', 0) for r in rows), default=0)}.", "rows": rows,
            "sdf": "".join(blocks)}


@server.tool("features", "Pharmacophore features of a molecule (donors, acceptors, aromatic, hydrophobic, charged) with "
             "their atoms, plus Crippen logP and Gasteiger charge per atom.",
             obj({"smiles": ONE}, ["smiles"]), group="3d")
def features(args: dict) -> dict:
    import os

    from rdkit.Chem import ChemicalFeatures, RDConfig, rdMolDescriptors, rdPartialCharges

    mol = _mol(args["smiles"])
    factory = ChemicalFeatures.BuildFeatureFactory(os.path.join(RDConfig.RDDataDir, "BaseFeatures.fdef"))
    found = [{"family": f.GetFamily(), "type": f.GetType(), "atoms": list(f.GetAtomIds())}
             for f in factory.GetFeaturesForMol(mol)]
    rdPartialCharges.ComputeGasteigerCharges(mol)
    contributions = rdMolDescriptors._CalcCrippenContribs(mol)
    atoms = [{"atom": a.GetIdx(), "element": a.GetSymbol(), "charge": sig(a.GetDoubleProp("_GasteigerCharge"), 3),
              "logp": round(contributions[a.GetIdx()][0], 3)} for a in mol.GetAtoms()]
    counts: dict[str, int] = {}
    for item in found:
        counts[item["family"]] = counts.get(item["family"], 0) + 1
    return {"summary": ", ".join(f"{v} {k}" for k, v in sorted(counts.items())) or "No features.",
            "features": found, "atoms": atoms}


if __name__ == "__main__":
    server.run_stdio()
