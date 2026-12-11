"""Helper for the CellGemma Live official Phonos add-on (/api/addons/v1/cellgemma/*).

The add-on (``addons/cellgemma-live``) talks to these functions through ``routes/api_addons.py``; they reuse the
CellGemma Studio relay (``routes/api_cellgemma.py``) so the add-on, the Studio page, the classic job and Copilot
send the same, model-card-conformant requests to the self-hosted container and read the same answer:

* input  -> ``api_cellgemma.build_request``: drug (SMILES + dose, optional drug combination), CRISPR knockdown
  (single or combined genes), cytokine (gene symbol, e.g. IFNG), clinical treatment (plain name) or free text,
  plus a sample control cell (tahoe / k562) or the user's own log1p baseline profile.
* output -> every gene CellGemma emitted, in its ranked order, with the untreated value, the dataset mean-shift
  baseline, the model's residual, the predicted value and the log-fold change (the decomposition the model card
  describes), plus the exact Stage-1 prompt and raw ``+GENE/-GENE`` text.
"""
from __future__ import annotations

import csv
import io
import json
import math
import os
import re
import time
import uuid
from typing import Any

from . import cellgemma_io as cg_io
from ..routes import api_cellgemma as cg_routes


CURATED_PRESETS: list[dict[str, Any]] = [
    {
        "id": "panobinostat", "label": "Panobinostat", "kind": "drug", "perturbation_type": "drug",
        "dataset": "tahoe", "cell_line": "A549 lung carcinoma", "drug_name": "Panobinostat",
        "drug_smiles": "Cc1[nH]c2ccccc2c1CCNCc1ccc(/C=C/C(=O)NO)cc1", "concentration_um": 0.5,
        "badge": "HDAC inhibitor",
        "summary": "Pan-HDAC inhibitor that opens silenced chromatin, triggering histone & cell-cycle arrest genes.",
    },
    {
        "id": "dasatinib", "label": "Dasatinib", "kind": "drug", "perturbation_type": "drug",
        "dataset": "tahoe", "cell_line": "A549 lung carcinoma", "drug_name": "Dasatinib",
        "drug_smiles": "Cc1nc(Nc2ncc(C(=O)Nc3c(C)cccc3Cl)s2)cc(N2CCN(CCO)CC2)n1", "concentration_um": 0.5,
        "badge": "SRC / ABL kinase inhibitor",
        "summary": "Dual SRC/ABL tyrosine kinase inhibitor dampening focal-adhesion & cytoskeletal signaling.",
    },
    {
        "id": "trametinib", "label": "Trametinib", "kind": "drug", "perturbation_type": "drug",
        "dataset": "tahoe", "cell_line": "A549 lung carcinoma", "drug_name": "Trametinib",
        "drug_smiles": "CC(=O)Nc1cccc(-n2c(=O)n(C3CC3)c(=O)c3c(Nc4ccc(I)cc4F)n(C)c(=O)c(C)c32)c1",
        "concentration_um": 0.5, "badge": "MEK1/2 inhibitor",
        "summary": "Allosteric MEK1/2 inhibitor shutting down MAPK/ERK transcriptional effectors (DUSP6, ETV4, SPRY2).",
    },
    {
        "id": "myc", "label": "Mute MYC", "kind": "crispr", "perturbation_type": "crispr",
        "dataset": "k562", "cell_line": "K562 leukemia", "target_gene": "MYC", "badge": "Master growth oncogene",
        "summary": "CRISPRi knockdown of MYC suppresses ribosome biogenesis, nucleotide synthesis, and proliferation.",
    },
    {
        "id": "dnmt1", "label": "Mute DNMT1", "kind": "crispr", "perturbation_type": "crispr",
        "dataset": "k562", "cell_line": "K562 leukemia", "target_gene": "DNMT1", "badge": "DNA methylation lock",
        "summary": "CRISPRi knockdown of maintenance methyltransferase DNMT1 derepresses epigenetically silenced loci.",
    },
]

FEATURED_GENES: list[dict[str, str]] = [
    {"symbol": "MYC", "role": "Master growth transcription factor"},
    {"symbol": "DNMT1", "role": "Maintenance DNA methyltransferase"},
    {"symbol": "TP53", "role": "Genome guardian & arrest trigger"},
    {"symbol": "CDK4", "role": "G1/S cell-cycle kinase"},
    {"symbol": "BCL2", "role": "Anti-apoptotic survival switch"},
    {"symbol": "KRAS", "role": "MAPK signaling GTPase"},
    {"symbol": "STAT3", "role": "Cytokine transcription factor"},
    {"symbol": "EGFR", "role": "Surface growth factor receptor"},
    {"symbol": "PARP1", "role": "DNA break sensor"},
    {"symbol": "EZH2", "role": "PRC2 histone methyltransferase"},
]

FEATURED_CYTOKINES: list[dict[str, str]] = [
    {"symbol": "IFNG", "role": "IFN-γ"}, {"symbol": "TNF", "role": "TNF-α"}, {"symbol": "IL6", "role": "IL-6"},
    {"symbol": "IL1B", "role": "IL-1β"}, {"symbol": "IL2", "role": "IL-2"}, {"symbol": "IL4", "role": "IL-4"},
    {"symbol": "IL10", "role": "IL-10"}, {"symbol": "IFNB1", "role": "IFN-β"}, {"symbol": "TGFB1", "role": "TGF-β1"},
]

KIND_LABELS = {"drug": "Small molecule", "crispr": "CRISPR knockdown", "cytokine": "Cytokine",
               "clinical": "Clinical treatment", "other": "Free text"}

# Static fallback networks for the CRISPR preview while no server is connected; with a server the
# partners come from the gene's own kg_sentences.json entry (``GENE functional PARTNER`` lines).
_FALLBACK_NETWORKS = {
    "MYC": ["MAX", "TRRAP", "EP300", "BIN1", "ZBTB17", "FBXW7", "GSK3B"],
    "DNMT1": ["UHRF1", "PCNA", "HDAC1", "EZH2", "DNMT3A", "USP7", "MECP2"],
    "TP53": ["MDM2", "CDKN1A", "ATM", "BAX", "BBC3", "GADD45A"],
    "IFNG": ["IFNGR1", "IFNGR2", "JAK2", "JAK1", "STAT1", "IL10"],
    "TNF": ["TNFRSF1A", "NFKB1", "TRAF2", "RIPK1", "TRADD", "CASP8"],
}

_ELEM_COLORS: dict[str, str] = {
    "C": "#94a3b8", "N": "#3b82f6", "O": "#ef4444", "S": "#eab308",
    "F": "#22c55e", "Cl": "#10b981", "Br": "#b45309", "I": "#a855f7", "P": "#f97316",
}


def _url(db) -> str:
    return cg_routes.endpoint_url(db)


def bootstrap_payload(db) -> dict[str, Any]:
    """Presets, the 13 decoders (with the perturbation kind each was trained on), featured genes and health."""
    srv = cg_routes.server_status(_url(db))
    state = srv.get("state") or "offline"
    status = "ready" if state == "ready" else ("loading" if state == "loading" else "offline")
    decoders = [
        {
            "id": did,
            "name": meta["label"],
            "modality": meta["group"],
            "kind": meta["kind"],
            "cell_context": meta.get("context") or meta["label"],
            "bundled_controls": bool(meta.get("has_sample_controls")),
        }
        for did, meta in cg_io.PRETRAINED_DECODERS.items()
    ]
    return {
        "model": cg_io.MODEL_ID,
        "presets": CURATED_PRESETS,
        "decoders": decoders,
        "kinds": [{"id": k, "label": v} for k, v in KIND_LABELS.items()],
        "default_dataset": dict(cg_io.DEFAULT_DATASET_FOR_KIND),
        "featured_genes": FEATURED_GENES,
        "featured_cytokines": FEATURED_CYTOKINES,
        "defaults": {"temperature": cg_io.DEFAULT_TEMPERATURE, "max_new_tokens": cg_routes.DEFAULT_MAX_NEW_TOKENS,
                     "max_new_tokens_full": cg_io.DEFAULT_MAX_NEW_TOKENS, "top_k_genes": cg_io.DEFAULT_TOP_K},
        "health": {"status": status, "ready": status == "ready", "detail": srv.get("detail") or "CellGemma server status",
                   "progress": srv.get("progress") or {}},
    }


def molecule_3d(smiles: str) -> dict[str, Any]:
    """Return normalized 3D atom/bond coordinates for a SMILES string (offloaded off eventlet hub)."""
    return cg_routes._offload(_molecule_3d_sync, smiles)


def _molecule_3d_sync(smiles: str) -> dict[str, Any]:
    """Compute normalized 3D atom/bond coordinates for a SMILES string."""
    clean = (smiles or "").strip()
    if not clean:
        return {"smiles": "", "atoms": [], "bonds": [], "atom_count": 0}
    try:
        from rdkit import Chem
        from rdkit.Chem import AllChem, Descriptors, rdMolDescriptors

        mol = Chem.MolFromSmiles(clean)
        if mol is not None:
            facts = {"formula": rdMolDescriptors.CalcMolFormula(mol), "mol_weight": round(Descriptors.MolWt(mol), 2),
                     "canonical_smiles": Chem.MolToSmiles(mol), "valid": True}
            mol_h = Chem.AddHs(mol)
            params = AllChem.ETKDGv3()
            params.randomSeed = 42
            if AllChem.EmbedMolecule(mol_h, params) != 0:
                AllChem.Compute2DCoords(mol)
                src = mol
            else:
                src = Chem.RemoveHs(mol_h)
            conf = src.GetConformer()
            coords = [
                (float(conf.GetAtomPosition(i).x), float(conf.GetAtomPosition(i).y), float(conf.GetAtomPosition(i).z))
                for i in range(src.GetNumAtoms())
            ]
            n = max(len(coords), 1)
            cx = sum(c[0] for c in coords) / n
            cy = sum(c[1] for c in coords) / n
            cz = sum(c[2] for c in coords) / n
            mr = max((math.sqrt((c[0] - cx) ** 2 + (c[1] - cy) ** 2 + (c[2] - cz) ** 2) for c in coords), default=1.0)
            sc = 1.0 / max(mr, 0.5)
            atoms = [
                {
                    "id": i,
                    "element": a.GetSymbol(),
                    "color": _ELEM_COLORS.get(a.GetSymbol(), "#94a3b8"),
                    "x": round((coords[i][0] - cx) * sc, 4),
                    "y": round((coords[i][1] - cy) * sc, 4),
                    "z": round((coords[i][2] - cz) * sc, 4),
                }
                for i, a in enumerate(src.GetAtoms())
            ]
            bonds = [
                {"source": b.GetBeginAtomIdx(), "target": b.GetEndAtomIdx(), "order": b.GetBondTypeAsDouble()}
                for b in src.GetBonds()
            ]
            return {"smiles": clean, "atom_count": len(atoms), "bond_count": len(bonds), "atoms": atoms,
                    "bonds": bonds, **facts}
        return {"smiles": clean, "atoms": [], "bonds": [], "atom_count": 0, "valid": False,
                "error": "RDKit could not read this SMILES."}
    except ImportError:
        pass
    except Exception:  # noqa: BLE001 - embedding failures fall back to the sketch below
        pass

    elems = re.findall(r"Cl|Br|[BCNOPSFIbcnops]", clean)[:40]
    atoms = []
    bonds = []
    for i, el in enumerate(elems):
        a = i * 0.8
        atoms.append({
            "id": i,
            "element": el.upper(),
            "color": _ELEM_COLORS.get(el.upper(), "#94a3b8"),
            "x": round(0.75 * math.cos(a), 4),
            "y": round(0.75 * math.sin(a), 4),
            "z": round(0.35 * math.sin(i * 1.2), 4),
        })
        if i > 0:
            bonds.append({"source": i - 1, "target": i, "order": 1})
    return {"smiles": clean, "atom_count": len(atoms), "bond_count": len(bonds), "atoms": atoms, "bonds": bonds,
            "sketch": True}


def _kg_partners(perturbation_text: str, gene: str, limit: int = 10) -> list[str]:
    """``GENE functional PARTNER`` lines of a kg_sentences.json entry -> partner symbols (first ``limit``)."""
    partners: list[str] = []
    for line in str(perturbation_text or "").splitlines():
        parts = line.replace("Gene knockdown:", "").split()
        if len(parts) >= 3 and parts[0].upper() == gene and parts[1] == "functional":
            other = parts[2].upper()
            if other != gene and other not in partners:
                partners.append(other)
        if len(partners) >= limit:
            break
    return partners


def gene_graph(gene: str, db=None, kind: str = "crispr") -> dict[str, Any]:
    """3D hub-and-partner network of the target gene for the CRISPR / cytokine preview.

    With a CellGemma server the partners are the gene's knowledge-graph partners, exactly the ones its
    prompt sentence lists; without one a small static network stands in (``source: "illustrative"``).
    """
    raw = (gene or "MYC").strip().upper()
    sym = re.split(r"[+,;\s]+", raw)[0] or "MYC"
    partners: list[str] = []
    source = "illustrative"
    total = 0
    if db is not None:
        try:
            url = _url(db)
            if url and cg_routes.server_status(url).get("connected"):
                # Any sample cell will do: only the perturbation block (the gene's kg sentence) is read.
                body = {"perturbation_type": "cytokine" if kind == "cytokine" else "crispr", "gene": sym,
                        "dataset": "k562", "cell_index": 0}
                text = cg_routes.call_prompt(url, body, timeout=20).get("perturbation_text") or ""
                partners = _kg_partners(text, sym)
                total = sum(1 for ln in text.splitlines() if " functional " in ln)
                source = "kg_sentences.json"
        except Exception:  # noqa: BLE001 - preview only; fall back to the static network
            partners = []
    if not partners:
        partners = _FALLBACK_NETWORKS.get(sym) or [g for g in ["TP53", "MYC", "CDK4", "HDAC1", "EZH2", "STAT3"] if g != sym][:6]
        source = "illustrative"
    nodes = [{"id": sym, "is_target": True, "x": 0.0, "y": 0.0, "z": 0.0}]
    edges = []
    m = max(len(partners), 1)
    for i, p in enumerate(partners):
        phi = math.acos(1 - 2 * (i + 0.5) / m)
        theta = math.pi * (1 + 5 ** 0.5) * i
        nodes.append({
            "id": p,
            "is_target": False,
            "x": round(0.82 * math.sin(phi) * math.cos(theta), 4),
            "y": round(0.82 * math.sin(phi) * math.sin(theta), 4),
            "z": round(0.82 * math.cos(phi), 4),
        })
        edges.append({"source": 0, "target": i + 1, "weight": 0.9})
    return {"gene": sym, "nodes": nodes, "edges": edges, "partners": partners, "source": source,
            "total_partners": total or len(partners)}


def _addon_to_studio(data: dict[str, Any]) -> dict[str, Any]:
    """Translate the add-on's field names to the Studio relay's (``build_request``)."""
    kind = cg_io.normalize_kind(data.get("perturbation_type") or data.get("kind"), default="drug")
    req: dict[str, Any] = {
        "kind": kind,
        "dataset": data.get("dataset") or cg_io.default_dataset(kind),
        "cell_idx": data.get("cell_idx", 0),
        "temperature": data.get("temperature", cg_io.DEFAULT_TEMPERATURE),
        "max_new_tokens": data.get("max_new_tokens", cg_routes.DEFAULT_MAX_NEW_TOKENS),
        "top_n": 200,
    }
    if data.get("seed") not in (None, ""):
        req["seed"] = data.get("seed")
    if data.get("control_expression"):
        req["control_expression"] = data.get("control_expression")
    if kind == "drug":
        req.update(drug_name=data.get("drug_name"), smiles=data.get("drug_smiles") or data.get("smiles"),
                   concentration_um=data.get("concentration_um", 0.5))
        extra = []
        for d in data.get("combination") or data.get("perturbations") or []:
            if isinstance(d, dict) and (d.get("drug_smiles") or d.get("smiles")):
                extra.append({"drug_name": d.get("drug_name"), "smiles": d.get("drug_smiles") or d.get("smiles"),
                              "concentration_um": d.get("concentration_um", data.get("concentration_um", 0.5))})
        if extra:
            req["perturbations"] = extra
    elif kind in ("crispr", "cytokine"):
        req["gene"] = data.get("target_gene") or data.get("gene") or data.get("cytokine")
    elif kind == "clinical":
        req["treatment"] = data.get("treatment") or data.get("perturbation_text")
    else:
        req["description"] = data.get("perturbation_text") or data.get("description")
    return req


def _local_prompt(body: dict[str, Any]) -> dict[str, Any]:
    """Prompt layout without a server: real perturbation block where possible, placeholders marked as such."""
    kind = body.get("perturbation_type")
    specs = body.get("perturbations") or [body]
    notes = []
    if kind in ("crispr", "cytokine"):
        genes = body.get("gene", "").split("+")
        placeholder = {g: f"{g}\n{g} functional … (knowledge-graph sentence from kg_sentences.json, filled in by "
                          "the CellGemma server)" for g in genes}
        pert = (cg_io.knockdown_perturbation_text if kind == "crispr" else cg_io.cytokine_perturbation_text)(
            "+".join(genes), placeholder)
        notes.append("Knowledge-graph sentences come from the CellGemma server's kg_sentences.json.")
    else:
        pert = cg_io.perturbation_text_for(
            [{"type": s.get("perturbation_type") or kind, "drug_name": s.get("drug_name"), "smiles": s.get("smiles"),
              "concentration": s.get("concentration"), "treatment": s.get("treatment"),
              "text": s.get("description")} for s in specs])
    prompt = (f"{cg_io.PROMPT_INSTRUCTION}\n\n{pert}\n\n"
              "Source: <top 1,000 expressed genes of the control cell, highest first>\n\n"
              "Mean Global prediction: <top 1,000 genes of max(0, control + mean_delta_global)>\nTarget: ")
    notes.append("Connect a CellGemma server to see the exact gene lists of the chosen cell.")
    return {"perturbation_text": pert, "prompt": prompt, "gemma4_turn": cg_io.wrap_gemma4_turn(prompt),
            "exact": False, "notes": notes}


def prompt_preview(data: dict[str, Any], db=None) -> dict[str, Any]:
    """The exact Stage-1 prompt (from the server when one is connected) and its Gemma 4 turn wrapping."""
    body = cg_routes.build_request(_addon_to_studio(data))
    url = _url(db) if db is not None else ""
    if url:
        try:
            out = cg_routes.call_prompt(url, body)
            return {"perturbation_text": out.get("perturbation_text", ""), "prompt": out.get("prompt", ""),
                    "gemma4_turn": out.get("gemma4_turn") or cg_io.wrap_gemma4_turn(out.get("prompt", "")),
                    "exact": True, "cell": out.get("cell") or {}, "warnings": out.get("warnings") or [],
                    "prompt_genes": out.get("prompt_genes"), "dataset": body["dataset"],
                    "cell_idx": body.get("cell_index", 0)}
        except cg_routes.CellGemmaError as exc:
            local = _local_prompt(body)
            local["notes"].insert(0, f"Server prompt unavailable: {exc}")
            return {**local, "dataset": body["dataset"], "cell_idx": body.get("cell_index", 0)}
    return {**_local_prompt(body), "dataset": body["dataset"], "cell_idx": body.get("cell_index", 0)}


_SURFACE_RE = re.compile(r"^(HLA-|CD\d|SLC\d|ITG[AB]|IL\d+R|EGFR|ERBB|MET$|FN1|ICAM|VCAM|TNFRSF|CXCR|CCR\d|"
                         r"KCN|SCN|CACN|AQP|ABC[A-G]\d|LRP\d|NOTCH|EPHA|EPHB|PTPR|CDH\d|TFRC|GYP|ANXA1$)")
_SECRETED_RE = re.compile(r"^(IL\d+$|CXCL|CCL\d|IFN[ABGLW]|TNF$|TGFB\d|VEGF|FGF\d|IGFBP|SERPIN|MMP\d|COL\d|"
                          r"GDF15|STC\d|SPP1|LGALS|MDK|MIF$|CSF\d)")
_NUCLEAR_RE = re.compile(r"^(H[1-4]-|H2A|H2B|H3C|H4C|HIST|MYC|TP53|DNMT|EZH|HDAC|CDK\d|CDKN|FOS|JUN|ATF\d|STAT\d|"
                         r"ETV\d|E2F\d|SOX\d|KLF\d|GATA\d|IRF\d|NFKB|RELA|RELB|SMAD|TCF|LEF1|POU|PAX\d|ZNF|ZBTB|"
                         r"MCM\d|POLR|RRP|NOP\d|NOL\d|WDR43|MKI67|TOP2A|PCNA|LMN[AB]|NPM\d|HMG|SNRP|HNRNP|SRSF|"
                         r"GADD45|DDIT\d|MDM2|BRCA|RAD51|XRCC)")
_MITO_RE = re.compile(r"^(MT-|NDUF|COX\d|ATP5|UQCR|SDH[A-D]|TOMM|TIMM|MRP[LS]|VDAC|PHB\d?$|SLC25A)")


def classify_location(sym: str) -> str:
    """Approximate subcellular compartment from the gene symbol (display only, not a model output)."""
    s = (sym or "").upper()
    if _MITO_RE.match(s):
        return "mitochondrion"
    if _SECRETED_RE.match(s):
        return "secreted"
    if _SURFACE_RE.match(s):
        return "surface"
    if _NUCLEAR_RE.match(s):
        return "nucleus"
    return "cytoplasm"


_classify_loc = classify_location  # older name


def _gene_entry(row: dict[str, Any]) -> dict[str, Any]:
    gene = str(row.get("gene") or "")
    lfc = float(row.get("lfc") if row.get("lfc") is not None else (row.get("predicted_lfc") or 0.0))
    control = row.get("control", row.get("baseline", row.get("control_expr")))
    mean_base = row.get("mean_baseline", row.get("global_mean", row.get("baseline_expr")))
    predicted = row.get("predicted", row.get("predicted_expr"))
    residual = row.get("residual", row.get("residual_delta"))
    mean_shift = row.get("mean_shift")
    if mean_shift is None and control is not None and mean_base is not None:
        mean_shift = round(float(mean_base) - float(control), 4)
    direction = row.get("direction") or ("up" if lfc >= 0 else "down")
    loc = classify_location(gene)
    fold = math.exp(max(-50.0, min(50.0, lfc)))
    return {
        "gene": gene,
        "direction": direction,
        "rank": row.get("rank", row.get("residual_rank")),
        "emit_rank": row.get("emit_rank"),
        "control": control,
        "mean_baseline": mean_base,
        "mean_shift": mean_shift,
        "residual": residual,
        "predicted": predicted,
        "lfc": round(lfc, 4),
        "fold_change": round(fold, 4),
        "pct_change": round((fold - 1) * 100, 2),
        "location": loc,
        # older field names, kept so saved results and the old add-on keep working
        "log_fold_change": round(lfc, 4),
        "baseline": control,
        "pct_shift": round((fold - 1) * 100, 1),
    }


def _shape_prediction_result(body: dict[str, Any], raw: dict[str, Any], elapsed: float, data: dict[str, Any]) -> dict[str, Any]:
    """Shape a raw CellGemma container prediction for the Live Studio add-on UI."""
    rows = raw.get("all_genes") or raw.get("changes") or []
    genes = [_gene_entry(r) for r in rows if isinstance(r, dict) and r.get("gene")]
    # The model's own order: up list then down list, each ranked by residual magnitude (earlier = larger).
    up = sorted([g for g in genes if g["direction"] == "up"], key=lambda g: (g["rank"] is None, g["rank"] or 0))
    down = sorted([g for g in genes if g["direction"] == "down"], key=lambda g: (g["rank"] is None, g["rank"] or 0))
    by_effect = sorted(genes, key=lambda g: abs(g["lfc"]), reverse=True)
    kind = body.get("perturbation_type")
    label = cg_routes.label_for(body)
    cell = raw.get("cell") or {}
    ds_id = body["dataset"]
    ds_meta = cg_io.PRETRAINED_DECODERS.get(ds_id, {})
    if cell.get("source") == "user":
        cell_txt = f"your baseline profile ({cell.get('matched_genes', '?')} matched genes)"
    else:
        cell_txt = f"{cell.get('cell_line') or ds_meta.get('context') or ds_id} cell #{cell.get('cell_index', body.get('cell_index', 0))}"
    warnings = list(raw.get("warnings") or [])
    if raw.get("note"):
        warnings.append(raw["note"])
    if not raw.get("decoded") and genes:
        warnings.append("Stage 2 (ExpressionDecoder) did not run: genes are ranked but have no magnitudes.")
    return {
        "model": cg_io.MODEL_ID,
        "dataset": ds_id,
        "dataset_label": ds_meta.get("label", ds_id),
        "perturbation_type": kind,
        "kind_label": KIND_LABELS.get(kind, kind),
        "label": label,
        "verdict": raw.get("headline") or f"{label}: {len(up)} up · {len(down)} down",
        "subtitle": f"{label} on {cell_txt} · {ds_meta.get('label', ds_id)}",
        "elapsed_sec": elapsed,
        "n_upregulated": raw.get("count_up", len(up)),
        "n_downregulated": raw.get("count_down", len(down)),
        "cell": cell,
        "expressed_genes": raw.get("expressed_genes"),
        "total_genes": raw.get("total_genes"),
        "prompt_genes": raw.get("prompt_genes"),
        "truncated": bool(raw.get("truncated")),
        "generated_tokens": raw.get("generated_tokens"),
        "max_new_tokens": raw.get("max_new_tokens", body.get("max_new_tokens")),
        "temperature": raw.get("temperature", body.get("temperature")),
        "seed": raw.get("seed", body.get("seed")),
        "decoded": bool(raw.get("decoded")),
        "warnings": warnings,
        "genes": genes,
        "top_degs": by_effect[:60],
        "up_degs": up,
        "down_degs": down,
        "perturbation_text": raw.get("perturbation_text") or "",
        "prompt_preview": raw.get("prompt") or "",
        "raw_output_text": raw.get("raw_output") or raw.get("raw_response") or "",
        "request_params": {k: v for k, v in data.items() if k != "control_expression"},
        "container_request": raw.get("request") or {},
    }


def predict_for_addon(db, data: dict[str, Any]) -> dict[str, Any]:
    """Run live CellGemma inference through the Studio relay and shape it for the add-on UI."""
    url = _url(db)
    if not url:
        raise cg_routes.CellGemmaError(cg_routes.server_status("")["detail"], 503)
    req_in = _addon_to_studio(data)
    t0 = time.perf_counter()
    body = cg_routes.build_request(req_in)
    raw = cg_routes.call_predict(url, body)
    elapsed = round(time.perf_counter() - t0, 2)
    return _shape_prediction_result(body, raw, elapsed, data)


_ACTIVE_RUNS: dict[str, dict[str, Any]] = {}


def _real_threading():
    try:
        import eventlet.patcher

        return eventlet.patcher.original("threading")
    except Exception:  # noqa: BLE001
        import threading

        return threading


def _prune_active_runs() -> None:
    if len(_ACTIVE_RUNS) <= 24:
        return
    done = sorted(
        ((k, v.get("finished_at") or v.get("started_at") or 0.0) for k, v in _ACTIVE_RUNS.items() if v.get("status") != "processing"),
        key=lambda item: item[1],
    )
    for k, _ in done[: max(0, len(_ACTIVE_RUNS) - 24)]:
        _ACTIVE_RUNS.pop(k, None)


def start_run_for_addon(app_obj, db, project_id: int, user_id: int, get_safe_project_path_fn, data: dict[str, Any]) -> dict[str, Any]:
    """Validate and launch a CellGemma Live prediction in a background OS thread.

    Inserts a ``processing`` job into ``jobs`` right away so the run is immediately visible in
    Project/Dashboard job lists, and returns in milliseconds without holding an HTTP connection
    open or blocking the eventlet hub.
    """
    from .model_access import denied_message

    denied = denied_message(db, user_id, "cellgemma")
    if denied:
        raise cg_routes.CellGemmaError(denied, 403)
    url = _url(db)
    if not url:
        raise cg_routes.CellGemmaError(cg_routes.server_status("")["detail"], 503)
    proj = db.execute("SELECT id, team_id FROM projects WHERE id = %s", (project_id,)).fetchone()
    if not proj:
        raise ValueError("Project not found")
    team_id = proj["team_id"]
    req_in = _addon_to_studio(data)
    body = cg_routes.build_request(req_in)
    base_label = cg_routes.label_for(body)
    job_label = f"{base_label} ({body['dataset']})"
    job_id = str(uuid.uuid4())
    req_params = {k: v for k, v in data.items() if k != "control_expression"}
    seq_summary = req_params.get("drug_smiles") or req_params.get("target_gene") or req_params.get("treatment") or base_label
    init_policy = {"job_name": job_label, "custom_params": req_params}

    db.execute(
        """
        INSERT INTO jobs (
            job_id, project_id, creator_id, name, model, status, sequence,
            message, policy
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            job_id, project_id, user_id, job_label[:160], "cellgemma", "processing",
            str(seq_summary)[:4000],
            "Running CellGemma prediction…",
            json.dumps(init_policy),
        ),
    )
    try:
        db.execute("INSERT INTO job_logs (job_id, status) VALUES (%s, %s)", (job_id, "processing"))
    except Exception:  # noqa: BLE001
        pass
    db.commit()

    started_at = time.time()
    _ACTIVE_RUNS[job_id] = {
        "job_id": job_id,
        "project_id": project_id,
        "label": job_label,
        "status": "processing",
        "started_at": started_at,
        "finished_at": None,
        "result": None,
        "error": None,
    }
    _prune_active_runs()

    def _worker() -> None:
        from .database import get_db as _get_db

        t0 = time.perf_counter()
        try:
            raw = cg_routes.call_predict(url, body)
            elapsed = round(time.perf_counter() - t0, 2)
            result = _shape_prediction_result(body, raw, elapsed, data)
            result["saved_job_id"] = job_id
            result["saved_view_url"] = f"/view_output/{job_id}"

            with app_obj.app_context():
                wdb = _get_db()
                project_dir = get_safe_project_path_fn(project_id, team_id)
                if not project_dir:
                    raise ValueError("Could not resolve project storage directory")
                os.makedirs(project_dir, exist_ok=True)
                json_filename = f"{job_id}_cellgemma.json"
                json_path = os.path.join(project_dir, json_filename)
                json_bytes = json.dumps(result, indent=2, ensure_ascii=False).encode("utf-8")
                with open(json_path, "wb") as fh:
                    fh.write(json_bytes)
                csv_filename = f"{job_id}_degs.csv"
                csv_path = os.path.join(project_dir, csv_filename)
                csv_bytes = genes_csv(result).encode("utf-8")
                with open(csv_path, "wb") as fh:
                    fh.write(csv_bytes)
                policy_meta = {
                    "job_name": job_label,
                    "custom_params": req_params,
                    "cellgemma_output": result,
                    "main_output": {"filename": json_filename, "size": len(json_bytes)},
                    "artifacts": [
                        {"filename": json_filename, "path": json_path, "size": len(json_bytes), "role": "main"},
                        {"filename": csv_filename, "path": csv_path, "size": len(csv_bytes), "role": "degs_csv"},
                    ],
                }
                wdb.execute(
                    """
                    UPDATE jobs
                    SET status = %s, message = %s, execution_time = %s, policy = %s,
                        output_file = %s, output_file_size = %s, output_display_name = %s,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE job_id = %s
                    """,
                    (
                        "completed",
                        f"Saved from CellGemma Live Add-on ({result.get('n_upregulated', 0)} up, {result.get('n_downregulated', 0)} down)",
                        float(elapsed),
                        json.dumps(policy_meta),
                        json_path, len(json_bytes), f"{job_label}.json",
                        job_id,
                    ),
                )
                try:
                    wdb.execute("INSERT INTO job_logs (job_id, status) VALUES (%s, %s)", (job_id, "completed"))
                except Exception:  # noqa: BLE001
                    pass
                wdb.commit()

            _ACTIVE_RUNS[job_id].update(status="completed", finished_at=time.time(), result=result, error=None)
        except Exception as exc:  # noqa: BLE001
            err_text = str(exc) or "CellGemma prediction failed."
            elapsed = round(time.perf_counter() - t0, 2)
            try:
                with app_obj.app_context():
                    wdb = _get_db()
                    wdb.execute(
                        "UPDATE jobs SET status = %s, message = %s, execution_time = %s, updated_at = CURRENT_TIMESTAMP WHERE job_id = %s",
                        ("failed", err_text[:1000], float(elapsed), job_id),
                    )
                    try:
                        wdb.execute("INSERT INTO job_logs (job_id, status) VALUES (%s, %s)", (job_id, "failed"))
                    except Exception:  # noqa: BLE001
                        pass
                    wdb.commit()
            except Exception:  # noqa: BLE001
                pass
            _ACTIVE_RUNS[job_id].update(status="failed", finished_at=time.time(), error=err_text)

    _real_threading().Thread(target=_worker, daemon=True, name=f"cg-live-{job_id[:8]}").start()
    return {"status": "processing", "job_id": job_id, "run_id": job_id, "label": job_label}


def get_run_status(db, project_id: int, job_id: str) -> dict[str, Any]:
    """Fast status/result lookup for an async CellGemma Live run (in-memory first, DB fallback)."""
    mem = _ACTIVE_RUNS.get(job_id)
    if mem and int(mem.get("project_id") or 0) == int(project_id):
        elapsed = round((mem["finished_at"] or time.time()) - mem["started_at"], 1)
        out: dict[str, Any] = {
            "status": mem["status"],
            "job_id": job_id,
            "label": mem.get("label") or "",
            "elapsed_sec": elapsed,
        }
        if mem["status"] == "completed" and mem.get("result") is not None:
            out["result"] = mem["result"]
        elif mem["status"] == "failed":
            out["error"] = mem.get("error") or "CellGemma prediction failed."
        return out

    row = db.execute(
        "SELECT job_id, name, status, message, execution_time, output_file, policy FROM jobs WHERE job_id = %s AND project_id = %s AND model = %s",
        (job_id, project_id, "cellgemma"),
    ).fetchone()
    if not row:
        raise ValueError("Run not found")
    status = str(row["status"] or "failed")
    out = {
        "status": status,
        "job_id": job_id,
        "label": row["name"] or "",
        "elapsed_sec": float(row["execution_time"] or 0.0),
    }
    if status == "completed":
        result = None
        out_file = row["output_file"]
        if out_file and os.path.isfile(out_file):
            try:
                with open(out_file, "r", encoding="utf-8") as fh:
                    result = json.load(fh)
            except Exception:  # noqa: BLE001
                result = None
        if result is None and row["policy"]:
            try:
                result = (json.loads(row["policy"]) or {}).get("cellgemma_output")
            except Exception:  # noqa: BLE001
                result = None
        if isinstance(result, dict):
            result.setdefault("saved_job_id", job_id)
            result.setdefault("saved_view_url", f"/view_output/{job_id}")
            out["result"] = result
    elif status == "failed":
        out["error"] = row["message"] or "CellGemma prediction failed."
    return out


def list_project_runs(db, project_id: int, limit: int = 8) -> list[dict[str, Any]]:
    """Recent CellGemma jobs in this project (including active in-flight runs)."""
    rows = db.execute(
        "SELECT job_id, name, status, message, execution_time, created_at FROM jobs "
        "WHERE project_id = %s AND model = %s ORDER BY id DESC LIMIT %s",
        (project_id, "cellgemma", limit),
    ).fetchall()
    out = []
    for r in rows:
        jid = r["job_id"]
        mem = _ACTIVE_RUNS.get(jid)
        status = mem["status"] if mem else str(r["status"] or "")
        elapsed = round((mem["finished_at"] or time.time()) - mem["started_at"], 1) if mem else float(r["execution_time"] or 0.0)
        out.append({
            "job_id": jid,
            "label": r["name"] or (mem.get("label") if mem else ""),
            "status": status,
            "message": r["message"] or "",
            "elapsed_sec": elapsed,
            "created_at": str(r["created_at"] or ""),
        })
    return out


CSV_COLUMNS = ["gene", "direction", "model_rank", "emit_rank", "control_log1p", "mean_shift_baseline_log1p",
               "mean_shift", "cellgemma_residual", "predicted_log1p", "delta_log1p", "fold_change_1p", "pct_change",
               "location_approx"]


def genes_csv(result: dict[str, Any]) -> str:
    """CSV of every emitted gene with the full decomposition (shared by the add-on download and saved jobs)."""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(CSV_COLUMNS)
    rows = result.get("genes") or result.get("top_degs") or []
    for d in rows:
        lfc = d.get("lfc", d.get("log_fold_change"))
        w.writerow([d.get("gene", ""), d.get("direction") or ("up" if float(lfc or 0) >= 0 else "down"),
                    d.get("rank", ""), d.get("emit_rank", ""), d.get("control", d.get("baseline", "")),
                    d.get("mean_baseline", ""), d.get("mean_shift", ""), d.get("residual", ""),
                    d.get("predicted", ""), lfc, d.get("fold_change", ""), d.get("pct_change", d.get("pct_shift", "")),
                    d.get("location", "")])
    return buf.getvalue()


def save_for_addon(db, project_id: int, user_id: int, get_safe_project_path_fn, job_name: str, result: dict[str, Any]) -> dict[str, Any]:
    """Save a Live Studio add-on prediction as a completed CellGemma job inside the project."""
    proj = db.execute("SELECT id, team_id FROM projects WHERE id = %s", (project_id,)).fetchone()
    if not proj:
        raise ValueError("Project not found")

    job_id = str(uuid.uuid4())
    project_dir = get_safe_project_path_fn(project_id, proj["team_id"])
    if not project_dir:
        raise ValueError("Could not resolve project storage directory")
    os.makedirs(project_dir, exist_ok=True)

    json_filename = f"{job_id}_cellgemma.json"
    json_path = os.path.join(project_dir, json_filename)
    json_bytes = json.dumps(result, indent=2, ensure_ascii=False).encode("utf-8")
    with open(json_path, "wb") as fh:
        fh.write(json_bytes)

    csv_filename = f"{job_id}_degs.csv"
    csv_path = os.path.join(project_dir, csv_filename)
    csv_bytes = genes_csv(result).encode("utf-8")
    with open(csv_path, "wb") as fh:
        fh.write(csv_bytes)

    label = (job_name or result.get("label") or "CellGemma Live Perturbation").strip()
    req_params = result.get("request_params") or {}
    seq_summary = req_params.get("drug_smiles") or req_params.get("target_gene") or req_params.get("treatment") or label
    policy_meta = {
        "job_name": label,
        "custom_params": req_params,
        "cellgemma_output": result,
        "main_output": {"filename": json_filename, "size": len(json_bytes)},
        "artifacts": [
            {"filename": json_filename, "path": json_path, "size": len(json_bytes), "role": "main"},
            {"filename": csv_filename, "path": csv_path, "size": len(csv_bytes), "role": "degs_csv"},
        ],
    }

    db.execute(
        """
        INSERT INTO jobs (
            job_id, project_id, creator_id, name, model, status, sequence,
            message, execution_time, policy,
            output_file, output_file_size, output_display_name
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            job_id, project_id, user_id, label[:160], "cellgemma", "completed", str(seq_summary)[:4000],
            f"Saved from CellGemma Live Add-on ({result.get('n_upregulated', 0)} up, {result.get('n_downregulated', 0)} down)",
            float(result.get("elapsed_sec") or 0.0),
            json.dumps(policy_meta),
            json_path, len(json_bytes), f"{label}.json",
        ),
    )
    try:
        db.execute("INSERT INTO job_logs (job_id, status) VALUES (%s, %s)", (job_id, "completed"))
    except Exception:  # noqa: BLE001 - optional table on minimal test DBs
        pass
    db.commit()
    return {"status": "success", "job_id": job_id, "project_id": project_id, "view_url": f"/view_output/{job_id}"}
