"""ADMET-AI v2 (swansonk14/admet_ai, MIT) — small-molecule ADMET & physicochemical prediction.

POST /biology/swansonk14/admet-ai/predict
  {
    "smiles": "CC(=O)Oc1ccccc1C(=O)O aspirin\\nCN1C=NC2=C1C(=O)N(C(=O)N2C)C caffeine",
    "ligand_file": "",                     # optional SDF / MOL / SMI file text (overrides smiles when set)
    "include_physchem": true,              # include 11 RDKit physicochemical & alert descriptors
    "include_drugbank_percentiles": true,  # include percentile ranks vs DrugBank approved drugs
    "atc_code": "",                        # optional DrugBank ATC therapeutic class name
    "property_group": "all"                # all | physchem | absorption | distribution | metabolism | excretion | toxicity
  }
->
  {
    "model": "admet-ai",
    "version": "...",
    "atc_code": null,
    "property_group": "all",
    "include_physchem": true,
    "include_drugbank_percentiles": true,
    "count": N,
    "molecules": [
      {
        "name": "aspirin",
        "smiles": "...",
        "canonical_smiles": "...",
        "summary": {...},
        "groups": {"Physicochemical": {...}, "Absorption": {...}, ...},
        "predictions": {...},
        "drugbank_percentiles": {...}
      }
    ]
  }
"""
import math
import os
import re

from phonos_server import DEVICE, create_app

MAX_SMILES_LEN = 512
MAX_MOLS = 128
_ALLOWED_SMILES = set("ABCDEFGHIKLMNOPRSTUVWXYZabcdefghiklmnoprstuvy0123456789@+-[]()=#$%/\\.:*~")

PROPERTY_GROUPS = {
    "all": None,
    "physchem": "Physicochemical",
    "physicochemical": "Physicochemical",
    "absorption": "Absorption",
    "distribution": "Distribution",
    "metabolism": "Metabolism",
    "excretion": "Excretion",
    "toxicity": "Toxicity",
}

SUMMARY_KEYS = (
    "molecular_weight",
    "logP",
    "QED",
    "tpsa",
    "Lipinski",
    "HIA_Hou",
    "Bioavailability_Ma",
    "Solubility_AqSolDB",
    "BBB_Martins",
    "hERG",
    "AMES",
    "DILI",
    "ClinTox",
)

# Fallback endpoint -> category map used if admet_info metadata is unavailable (e.g. unit tests).
_FALLBACK_CATEGORIES = {
    "molecular_weight": "Physicochemical",
    "logP": "Physicochemical",
    "hydrogen_bond_acceptors": "Physicochemical",
    "hydrogen_bond_donors": "Physicochemical",
    "Lipinski": "Physicochemical",
    "QED": "Physicochemical",
    "stereo_centers": "Physicochemical",
    "tpsa": "Physicochemical",
    "PAINS_alert": "Physicochemical",
    "BRENK_alert": "Physicochemical",
    "NIH_alert": "Physicochemical",
    "HIA_Hou": "Absorption",
    "Bioavailability_Ma": "Absorption",
    "Solubility_AqSolDB": "Absorption",
    "Lipophilicity_AstraZeneca": "Absorption",
    "HydrationFreeEnergy_FreeSolv": "Absorption",
    "Caco2_Wang": "Absorption",
    "PAMPA_NCATS": "Absorption",
    "Pgp_Broccatelli": "Absorption",
    "BBB_Martins": "Distribution",
    "PPBR_AZ": "Distribution",
    "VDss_Lombardo": "Distribution",
    "Half_Life_Obach": "Excretion",
    "Clearance_Hepatocyte_AZ": "Excretion",
    "Clearance_Microsome_AZ": "Excretion",
    "CYP1A2_Veith": "Metabolism",
    "CYP2C19_Veith": "Metabolism",
    "CYP2C9_Veith": "Metabolism",
    "CYP2D6_Veith": "Metabolism",
    "CYP3A4_Veith": "Metabolism",
    "CYP2C9_Substrate_CarbonMangels": "Metabolism",
    "CYP2D6_Substrate_CarbonMangels": "Metabolism",
    "CYP3A4_Substrate_CarbonMangels": "Metabolism",
    "hERG": "Toxicity",
    "ClinTox": "Toxicity",
    "AMES": "Toxicity",
    "DILI": "Toxicity",
    "Carcinogens_Lagunin": "Toxicity",
    "LD50_Zhu": "Toxicity",
    "Skin_Reaction": "Toxicity",
    "NR-AR": "Toxicity",
    "NR-AR-LBD": "Toxicity",
    "NR-AhR": "Toxicity",
    "NR-Aromatase": "Toxicity",
    "NR-ER": "Toxicity",
    "NR-ER-LBD": "Toxicity",
    "NR-PPAR-gamma": "Toxicity",
    "SR-ARE": "Toxicity",
    "SR-ATAD5": "Toxicity",
    "SR-HSE": "Toxicity",
    "SR-MMP": "Toxicity",
    "SR-p53": "Toxicity",
}

STATE = {"model": None, "version": "", "categories": dict(_FALLBACK_CATEGORIES)}


def load():
    import importlib.metadata
    import torch
    from admet_ai import ADMETModel
    from admet_ai.admet_info import get_admet_info

    if DEVICE != "cuda":
        torch.set_num_threads(max(1, os.cpu_count() or 1))
    # num_workers=0 avoids PyTorch DataLoader /dev/shm exhaustion inside Docker containers.
    model = ADMETModel(include_physchem=True, num_workers=0)
    if DEVICE != "cuda":
        model.device = "cpu"
    STATE["model"] = model
    try:
        STATE["version"] = importlib.metadata.version("admet-ai")
    except Exception:  # noqa: BLE001
        STATE["version"] = "2.x"
    try:
        info = get_admet_info()
        STATE["categories"] = dict(zip(info["id"], info["category"]))
    except Exception:  # noqa: BLE001
        STATE["categories"] = dict(_FALLBACK_CATEGORIES)


def _as_bool(value, default):
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"Expected boolean value, got {value!r}.")


def clean_smiles(raw):
    smi = str(raw or "").strip()
    if not smi or set(smi) - _ALLOWED_SMILES:
        raise ValueError(f"Invalid SMILES string: {raw!r}.")
    if len(smi) > MAX_SMILES_LEN:
        raise ValueError(f"SMILES too long (max {MAX_SMILES_LEN} characters).")
    return smi


def _canonicalize(smi):
    try:
        from rdkit import Chem
    except ImportError:
        return smi
    mol = Chem.MolFromSmiles(smi)
    if mol is None:
        raise ValueError(f"RDKit could not parse SMILES: {smi!r}.")
    return Chem.MolToSmiles(mol, canonical=True)


def _parse_smiles_text(text):
    entries = []
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        # Support either "SMILES name" (whitespace/tab) or comma-separated SMILES on one line.
        if "\t" in line:
            parts = [p.strip() for p in line.split("\t", 1)]
            smi = clean_smiles(parts[0])
            name = parts[1] if len(parts) > 1 and parts[1] else ""
            entries.append({"smiles": smi, "name": name})
        elif "," in line and " " not in line:
            for token in line.split(","):
                tok = token.strip()
                if tok:
                    entries.append({"smiles": clean_smiles(tok), "name": ""})
        else:
            parts = line.split(None, 1)
            smi = clean_smiles(parts[0])
            name = parts[1].strip() if len(parts) > 1 else ""
            entries.append({"smiles": smi, "name": name})
    return entries


def _parse_ligand_file(text):
    raw = str(text or "")
    stripped = raw.strip()
    if not stripped:
        return []
    # Detect SDF / MOL blocks vs plain SMILES listing.
    if "V2000" in stripped[:2000] or "V3000" in stripped[:2000] or "M  END" in stripped:
        try:
            from rdkit import Chem
        except ImportError as exc:
            raise ValueError("RDKit is required to parse SDF/MOL ligand files.") from exc
        suppl = Chem.SDMolSupplier()
        suppl.SetData(raw, sanitize=True, removeHs=True)
        entries = []
        for idx, mol in enumerate(suppl):
            if mol is None:
                continue
            smi = Chem.MolToSmiles(mol, canonical=True)
            name = (mol.GetProp("_Name") if mol.HasProp("_Name") else "").strip() or f"ligand_{idx + 1}"
            entries.append({"smiles": smi, "name": name})
        if not entries:
            mol = Chem.MolFromMolBlock(raw, sanitize=True, removeHs=True)
            if mol is not None:
                smi = Chem.MolToSmiles(mol, canonical=True)
                name = (mol.GetProp("_Name") if mol.HasProp("_Name") else "").strip() or "ligand_1"
                entries.append({"smiles": smi, "name": name})
        if not entries:
            raise ValueError("Could not read any valid molecules from 'ligand_file'.")
        return entries
    return _parse_smiles_text(raw)


def parse(body):
    if not isinstance(body, dict):
        raise ValueError("Request body must be a JSON object.")

    ligand_file = body.get("ligand_file")
    if isinstance(ligand_file, str) and ligand_file.strip():
        raw_entries = _parse_ligand_file(ligand_file)
    else:
        raw = body.get("molecules") or body.get("smiles_list") or body.get("smiles")
        raw_entries = []
        if isinstance(raw, str):
            raw_entries = _parse_smiles_text(raw)
        elif isinstance(raw, list):
            for item in raw:
                if isinstance(item, dict):
                    smi = item.get("smiles") or item.get("smi")
                    if smi is not None and str(smi).strip():
                        raw_entries.append({
                            "smiles": clean_smiles(smi),
                            "name": str(item.get("name") or item.get("id") or "").strip(),
                        })
                elif item is not None and str(item).strip():
                    raw_entries.append({"smiles": clean_smiles(item), "name": ""})
        elif raw is not None:
            raise ValueError("'smiles' must be a string or list of SMILES strings.")

    if not raw_entries:
        raise ValueError("Provide at least one molecule via 'smiles' or 'ligand_file'.")
    if len(raw_entries) > MAX_MOLS:
        raise ValueError(f"At most {MAX_MOLS} molecules per request (got {len(raw_entries)}).")

    molecules = []
    for idx, entry in enumerate(raw_entries, 1):
        canon = _canonicalize(entry["smiles"])
        molecules.append({
            "name": entry["name"] or f"molecule_{idx}",
            "smiles": entry["smiles"],
            "canonical_smiles": canon,
        })

    include_physchem = _as_bool(body.get("include_physchem"), True)
    include_percentiles = _as_bool(body.get("include_drugbank_percentiles"), True)

    atc_raw = str(body.get("atc_code") or "").strip().lower()
    if atc_raw and not re.match(r"^[a-z0-9 ,\-./()]+$", atc_raw):
        raise ValueError(f"Invalid 'atc_code': {atc_raw!r}.")
    atc_code = atc_raw or None
    if atc_code and not include_percentiles:
        raise ValueError("'atc_code' requires 'include_drugbank_percentiles' to be enabled.")

    group_raw = str(body.get("property_group") or "all").strip().lower()
    if group_raw not in PROPERTY_GROUPS:
        allowed = ", ".join(sorted(k for k in PROPERTY_GROUPS if k != "physicochemical"))
        raise ValueError(f"Unknown 'property_group' {group_raw!r}; choose one of {allowed}.")

    return {
        "molecules": molecules,
        "include_physchem": include_physchem,
        "include_drugbank_percentiles": include_percentiles,
        "atc_code": atc_code,
        "property_group": "physchem" if group_raw == "physicochemical" else group_raw,
        "group_filter": PROPERTY_GROUPS[group_raw],
    }


def _round_num(value):
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return round(num, 4)


def _format_row(mol_meta, raw_row, group_filter, categories, include_percentiles):
    preds = {}
    percentiles = {}
    for key, val in raw_row.items():
        if key.endswith("_percentile") and "_drugbank_approved" in key:
            if not include_percentiles:
                continue
            prop = key.split("_drugbank_approved", 1)[0]
            percentiles[prop] = _round_num(val)
        else:
            preds[key] = _round_num(val)

    summary = {k: preds[k] for k in SUMMARY_KEYS if k in preds}

    groups = {}
    filtered_preds = {}
    filtered_pcts = {}
    for prop, val in preds.items():
        cat = categories.get(prop, "Other")
        if group_filter and cat != group_filter:
            continue
        filtered_preds[prop] = val
        groups.setdefault(cat, {})[prop] = val
        if prop in percentiles:
            filtered_pcts[prop] = percentiles[prop]

    record = {
        "name": mol_meta["name"],
        "smiles": mol_meta["smiles"],
        "canonical_smiles": mol_meta["canonical_smiles"],
        "summary": summary,
        "groups": groups,
        "predictions": filtered_preds,
    }
    if include_percentiles:
        record["drugbank_percentiles"] = filtered_pcts
    return record


def infer(body):
    spec = parse(body)
    model = STATE["model"]
    if model is None:
        raise RuntimeError("ADMET-AI model is not loaded.")

    smiles_batch = [m["canonical_smiles"] for m in spec["molecules"]]
    prev_physchem = getattr(model, "include_physchem", True)
    prev_drugbank = getattr(model, "drugbank", None)
    prev_atc = getattr(model, "atc_code", None)

    try:
        model.include_physchem = spec["include_physchem"]
        if not spec["include_drugbank_percentiles"]:
            model.drugbank = None
        elif spec["atc_code"] != prev_atc:
            model.atc_code = spec["atc_code"]

        raw_out = model.predict(smiles=smiles_batch)
    finally:
        model.include_physchem = prev_physchem
        if getattr(model, "drugbank", None) is None and prev_drugbank is not None:
            model.drugbank = prev_drugbank
        if prev_drugbank is not None and getattr(model, "atc_code", None) != prev_atc:
            try:
                model.atc_code = prev_atc
            except Exception:  # noqa: BLE001
                pass

    if isinstance(raw_out, dict):
        rows = [raw_out]
    elif hasattr(raw_out, "iterrows"):
        rows = [row.to_dict() for _, row in raw_out.iterrows()]
    elif isinstance(raw_out, list):
        rows = list(raw_out)
    else:
        raise RuntimeError(f"Unexpected ADMET-AI output type: {type(raw_out).__name__}")

    if len(rows) != len(spec["molecules"]):
        raise RuntimeError(
            f"ADMET-AI returned {len(rows)} rows for {len(spec['molecules'])} valid molecules."
        )

    categories = STATE["categories"]
    out_mols = [
        _format_row(meta, row, spec["group_filter"], categories, spec["include_drugbank_percentiles"])
        for meta, row in zip(spec["molecules"], rows)
    ]

    return {
        "model": "admet-ai",
        "version": STATE["version"] or "2.x",
        "atc_code": spec["atc_code"],
        "property_group": spec["property_group"],
        "include_physchem": spec["include_physchem"],
        "include_drugbank_percentiles": spec["include_drugbank_percentiles"],
        "count": len(out_mols),
        "molecules": out_mols,
    }


app = create_app("ADMET-AI", "/biology/swansonk14/admet-ai/predict", load, infer)
