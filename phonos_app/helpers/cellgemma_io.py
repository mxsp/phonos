"""CellGemma (google/cellgemma-e4b) input/output formatting and parsing.

Implements the two-stage perturbation contract Google DeepMind publishes for CellGemma:
  * https://deepmind.google/models/gemma/cellgemma/
  * https://gemma.ai/models/cellgemma/inference/#2-format-perturbation-prompts
  * the model card on huggingface.co/google/cellgemma-e4b ("Best Practices")
  * the reference engine of the official Hugging Face Space (google/cellgemma)

Input (Stage 1 prompt), fixed order, exact labels:
    <preamble>\n\n<perturbation block(s)>\n\nSource: <top-1000 genes>\n\nMean Global prediction: <top-1000 genes>\nTarget:␠
    wrapped as ``<bos><|turn>user\n{prompt}<turn|>\n<|turn>model\n`` and tokenised with add_special_tokens=False.

Perturbation blocks ("Describing Perturbations" on the model card):
  * small molecule  ``Drug name: …\nDrug SMILES: …\nConcentration: 0.5 uM`` (explicit units)
  * genetic         ``Gene knockdown: <kg_sentences.json[GENE]>`` (never the bare symbol)
  * cytokine        the cytokine's gene symbol followed by its knowledge-graph sentence
                    (``kg_sentences.json`` entries already start with the symbol, e.g. ``IFNG\nIFNG functional IFNGR1 …``)
  * clinical        the treatment as a plain-text name
  * combinations    each perturbation written out in full, one after another

Output (Stage 1): ranked ``+GENE`` (up) / ``-GENE`` (down) residual DEGs relative to the mean-shift baseline,
earlier = larger residual. Stage 2 (dataset ExpressionDecoder) turns them into expression / LFC vectors.

This module is pure Python (no PyTorch, NumPy, Flask, or DB imports) so it can be shared by the Phonos web
app, the classic job worker, the CellGemma Live add-on, Pandora tools, unit tests and the self-hosted
``deploy/models/cellgemma`` container.
"""
from __future__ import annotations

import csv
import io
import json
import math
import re
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

MODEL_ID = "google/cellgemma-e4b"

# Fixed instruction preamble required verbatim by CellGemma.
# Rewording it, adding a system prompt, or inserting <|think|> degrades outputs.
PROMPT_INSTRUCTION = (
    "Examine how the single-cell sample, captured in 'Source:', responds"
    " transcriptionally to the perturbation under the stated experimental"
    " conditions. You are given the dataset-wide average prediction in 'Mean"
    " Global prediction:' and you need to predict the residual from that mean"
    " to the true final expression."
)

# Task one-hot encoding for the Stage-2 ExpressionDecoder `mean_global` residual task.
MEAN_GLOBAL_TASK_ONE_HOT = [0.0] * 7 + [1.0]

DEFAULT_TOP_K = 1000
DEFAULT_TEMPERATURE = 0.7       # model card "Sampling Parameters" (matches the evaluation setup)
DEFAULT_MAX_NEW_TOKENS = 2048   # owner 2026-12-12: faster default; 8192 = full ranked list (see TRUNCATED_LIST_FLOOR)
# When generation stops at max_new_tokens the list is cut short. The official Space then feeds the
# decoder list lengths of at least 550 so ranks keep the scale of a complete prediction.
TRUNCATED_LIST_FLOOR = 550

# Perturbation kinds and the aliases older callers send.
PERTURBATION_KINDS = ("drug", "crispr", "cytokine", "clinical", "other")
_KIND_ALIASES = {
    "drug": "drug", "small_molecule": "drug", "compound": "drug", "molecule": "drug",
    "crispr": "crispr", "knockdown": "crispr", "crispri": "crispr", "crispra": "crispr",
    "gene_knockdown": "crispr", "genetic": "crispr",
    "cytokine": "cytokine",
    "clinical": "clinical", "clinical_treatment": "clinical", "treatment": "clinical",
    "other": "other", "custom": "other", "text": "other",
}

# Pretrained ExpressionDecoders shipped under `decoders/<dataset>/` in google/cellgemma-e4b.
# ``kind`` is the perturbation family the decoder was trained on; only tahoe and k562 ship sample
# control cells in controls_sample.json, every other decoder needs the user's own baseline profile.
PRETRAINED_DECODERS: Dict[str, Dict[str, Any]] = {
    "tahoe":      {"group": "small_molecule", "kind": "drug",     "label": "Tahoe-100M (drugs, cancer cell lines)", "context": "A549 lung carcinoma (sample cells)", "has_sample_controls": True},
    "sciplex":    {"group": "small_molecule", "kind": "drug",     "label": "sci-Plex 3 (drugs)", "context": "A549 / K562 / MCF7", "has_sample_controls": False},
    "emeraldbay": {"group": "small_molecule", "kind": "drug",     "label": "EmeraldBay (drugs and combinations)", "context": "Cancer cell lines", "has_sample_controls": False},
    "l1000":      {"group": "small_molecule", "kind": "drug",     "label": "LINCS L1000 (drugs, bulk)", "context": "L1000 bulk assay", "has_sample_controls": False},
    "k562":       {"group": "crispr",         "kind": "crispr",   "label": "Replogle K562 (CRISPRi)", "context": "K562 leukemia (sample cells)", "has_sample_controls": True},
    "rpe1":       {"group": "crispr",         "kind": "crispr",   "label": "Replogle RPE1 (CRISPRi)", "context": "RPE1 retinal epithelium", "has_sample_controls": False},
    "hepg2":      {"group": "crispr",         "kind": "crispr",   "label": "Nadig HepG2 (CRISPRi)", "context": "HepG2 hepatocellular", "has_sample_controls": False},
    "jurkat":     {"group": "crispr",         "kind": "crispr",   "label": "Nadig Jurkat (CRISPRi)", "context": "Jurkat T cells", "has_sample_controls": False},
    "norman":     {"group": "crispr",         "kind": "crispr",   "label": "Norman K562 (single and paired CRISPRa)", "context": "K562 (combinations)", "has_sample_controls": False},
    "vcc":        {"group": "crispr",         "kind": "crispr",   "label": "Virtual Cell Challenge (CRISPRi)", "context": "Human embryonic stem cells", "has_sample_controls": False},
    "parse":      {"group": "cytokine",       "kind": "cytokine", "label": "Parse 10M PBMC (cytokines)", "context": "Donor PBMCs", "has_sample_controls": False},
    "dong":       {"group": "cytokine",       "kind": "cytokine", "label": "Dong PBMC (cytokines)", "context": "PBMC subpopulations", "has_sample_controls": False},
    "tisch":      {"group": "clinical",       "kind": "clinical", "label": "TISCH2 (clinical cohorts)", "context": "Tumour microenvironment", "has_sample_controls": False},
}

SAMPLE_CONTROL_DATASETS = tuple(k for k, v in PRETRAINED_DECODERS.items() if v["has_sample_controls"])
DEFAULT_DATASET_FOR_KIND = {"drug": "tahoe", "crispr": "k562", "cytokine": "parse", "clinical": "tisch", "other": "tahoe"}

_SMILES_CHARS_RE = re.compile(r"^[A-Za-z0-9@+\-\[\]()=#$%/\\.*:]+$")
_GENE_SYMBOL_RE = re.compile(r"^[A-Za-z][A-Za-z0-9._\-]{0,31}$")
_CONC_UNIT_RE = re.compile(r"^[A-Za-zµμ/%0-9.\-]{1,16}$")
_FORBIDDEN_PROMPT_TOKENS = ("<|think|>", "<|thought|>", "<|turn>system")
_GENE_SPLIT_RE = re.compile(r"[,;+\s]+")


def normalize_kind(raw: Any, default: str = "drug") -> str:
    """Map a perturbation type (or a legacy alias such as ``knockdown`` / ``custom``) to a canonical kind."""
    key = str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    if not key:
        return default
    kind = _KIND_ALIASES.get(key)
    if kind is None:
        raise ValueError(f"Unknown perturbation type {raw!r}; use one of {', '.join(PERTURBATION_KINDS)}.")
    return kind


def default_dataset(kind: str) -> str:
    return DEFAULT_DATASET_FOR_KIND.get(kind, "tahoe")


def normalize_gene_symbol(gene: str) -> str:
    """Return an uppercase HGNC-style gene symbol, raising ValueError if invalid."""
    sym = str(gene or "").strip().upper()
    if not sym or not _GENE_SYMBOL_RE.match(sym):
        raise ValueError(f"Invalid gene symbol: {gene!r}.")
    return sym


def normalize_target_genes(raw: Any) -> List[str]:
    """Parse one or more target gene symbols (string or list) into uppercase HGNC symbols."""
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        parts = [str(x).strip() for x in raw if str(x).strip()]
    else:
        parts = [p.strip() for p in _GENE_SPLIT_RE.split(str(raw).strip()) if p.strip()]
    out: List[str] = []
    seen = set()
    for part in parts:
        sym = normalize_gene_symbol(part)
        if sym not in seen:
            seen.add(sym)
            out.append(sym)
    return out


def format_concentration(value: Any, unit: str = "uM") -> str:
    """``0.5`` -> ``"0.5 uM"``; text that already carries a unit (``"10 nM"``) is kept.

    Numbers are written the way the official helper writes them (``f"{concentration_um} uM"`` with a
    float), so 5 becomes ``5.0 uM`` exactly as in the reference notebook and Space.
    """
    if isinstance(value, str):
        text = " ".join(value.split())
        if not text:
            raise ValueError("Concentration is required for a drug perturbation.")
        match = re.fullmatch(r"([0-9]*\.?[0-9]+(?:[eE][-+]?[0-9]+)?)\s*([A-Za-zµμ/%]{1,16})?", text)
        if not match:
            raise ValueError(f"Invalid concentration {value!r}; use a number with a unit, e.g. 0.5 uM.")
        num_text, text_unit = match.group(1), match.group(2)
        if text_unit:
            if float(num_text) <= 0:
                raise ValueError("Concentration must be greater than zero.")
            return f"{num_text} {text_unit}"
        value = num_text
    try:
        conc = float(value)
    except (TypeError, ValueError):
        raise ValueError("'concentration_um' must be a number.") from None
    if not math.isfinite(conc):
        raise ValueError("Concentration must be a finite number.")
    if conc <= 0:
        raise ValueError("Concentration must be greater than zero.")
    unit_clean = str(unit or "uM").strip()
    if not _CONC_UNIT_RE.match(unit_clean):
        raise ValueError(f"Invalid concentration unit: {unit!r}.")
    return f"{conc} {unit_clean}"


def drug_perturbation_text(
    drug_name: str,
    smiles: str,
    concentration_um: Any,
    unit: str = "uM",
) -> str:
    """Format small-molecule perturbation metadata in CellGemma's exact template."""
    name = " ".join(str(drug_name or "").split()).strip()
    if not name:
        raise ValueError("'drug_name' is required for a drug perturbation.")
    smi = re.sub(r"\s+", "", str(smiles or ""))
    if not smi or len(smi) > 1000 or not _SMILES_CHARS_RE.match(smi):
        raise ValueError("'drug_smiles' must be a valid single-line SMILES string.")
    return (
        f"Drug name: {name}\n"
        f"Drug SMILES: {smi}\n"
        f"Concentration: {format_concentration(concentration_um, unit)}"
    )


def _kg_lookup(kg_sentences: Mapping[str, str]) -> Dict[str, str]:
    if isinstance(kg_sentences, dict) and all(isinstance(k, str) and k == k.upper() for k in list(kg_sentences)[:50]):
        return kg_sentences  # already upper-cased (avoid copying 20k entries per call)
    return {str(k).upper(): str(v) for k, v in kg_sentences.items()}


def kg_sentence(gene: str, kg_sentences: Mapping[str, str]) -> str:
    """The gene's knowledge-graph sentence from kg_sentences.json, stripped ('' when unknown)."""
    sent = _kg_lookup(kg_sentences).get(normalize_gene_symbol(gene)) or ""
    return str(sent).strip()


def _sentences_for(genes: List[str], kg_sentences: Mapping[str, str], what: str) -> List[str]:
    lookup = _kg_lookup(kg_sentences)
    sentences: List[str] = []
    missing: List[str] = []
    for sym in genes:
        sent = lookup.get(sym)
        if sent and str(sent).strip():
            sentences.append(str(sent).strip())
        else:
            missing.append(sym)
    if missing:
        raise ValueError(
            f"{what} gene(s) not found in CellGemma kg_sentences.json: {', '.join(missing)}. "
            "Use uppercase HGNC symbols of human protein-coding genes."
        )
    return sentences


def knockdown_perturbation_text(target_gene: Any, kg_sentences: Mapping[str, str]) -> str:
    """Format a single or combinatorial genetic knockdown using ``kg_sentences.json``."""
    genes = normalize_target_genes(target_gene)
    if not genes:
        raise ValueError("'target_gene' is required for a genetic knockdown perturbation.")
    sentences = _sentences_for(genes, kg_sentences, "Target")
    return combine_perturbation_blocks(f"Gene knockdown: {s}" for s in sentences)


def cytokine_perturbation_text(cytokine_gene: Any, kg_sentences: Mapping[str, str]) -> str:
    """Format one or more cytokines as gene symbol + knowledge-graph sentence (model card, "Cytokines").

    ``kg_sentences.json`` entries begin with the symbol on their own line (``IFNG\\nIFNG functional …``),
    so the entry is used as is; an entry that does not start with the symbol gets it prepended.
    """
    genes = normalize_target_genes(cytokine_gene)
    if not genes:
        raise ValueError("'cytokine' is required for a cytokine perturbation (gene symbol, e.g. IFNG for IFN-γ).")
    sentences = _sentences_for(genes, kg_sentences, "Cytokine")
    blocks = []
    for sym, sent in zip(genes, sentences):
        first = sent.split(None, 1)[0].upper() if sent.split() else ""
        blocks.append(sent if first == sym else f"{sym}\n{sent}")
    return combine_perturbation_blocks(blocks)


def clinical_perturbation_text(treatment: Any) -> str:
    """Clinical treatments are written as a plain-text name (model card, "Clinical treatments")."""
    name = " ".join(str(treatment or "").split()).strip()
    if not name:
        raise ValueError("Enter the clinical treatment's name, e.g. Pembrolizumab.")
    if len(name) > 300:
        raise ValueError("The treatment name is too long (300 characters at most).")
    return name


def combine_perturbation_blocks(blocks: Iterable[str]) -> str:
    """Combinatorial perturbations: every block written out in full, one after another."""
    parts = [str(b).strip() for b in blocks if str(b or "").strip()]
    if not parts:
        raise ValueError("No perturbation to describe.")
    return "\n\n".join(parts)


def perturbation_block(spec: Mapping[str, Any], kg_sentences: Optional[Mapping[str, str]] = None) -> str:
    """One perturbation in the card's format from a spec dict.

    ``spec`` keys: ``type`` (see :data:`PERTURBATION_KINDS`) and, by type, ``drug_name`` / ``smiles`` /
    ``concentration`` (or ``concentration_um`` + ``concentration_unit``), ``gene``, ``treatment``, ``text``.
    """
    kind = normalize_kind(spec.get("type") or spec.get("perturbation_type") or spec.get("kind"))
    if kind == "drug":
        smiles = spec.get("smiles") or spec.get("drug_smiles") or ""
        name = spec.get("drug_name") or spec.get("name") or ""
        conc = spec.get("concentration")
        if conc in (None, ""):
            conc = spec.get("concentration_um", 0.5)
        return drug_perturbation_text(name, smiles, conc, spec.get("concentration_unit") or "uM")
    if kind in ("crispr", "cytokine"):
        if kg_sentences is None:
            raise ValueError("kg_sentences.json is needed to describe gene perturbations.")
        genes = spec.get("gene") or spec.get("genes") or spec.get("target_gene") or spec.get("cytokine")
        if kind == "crispr":
            return knockdown_perturbation_text(genes, kg_sentences)
        return cytokine_perturbation_text(genes, kg_sentences)
    if kind == "clinical":
        return clinical_perturbation_text(spec.get("treatment") or spec.get("text") or spec.get("description"))
    text = str(spec.get("text") or spec.get("description") or spec.get("perturbation_text") or "").strip()
    if not text:
        raise ValueError("Describe the perturbation.")
    for forbidden in _FORBIDDEN_PROMPT_TOKENS:
        if forbidden in text:
            raise ValueError(f"Perturbation text must not contain {forbidden!r}.")
    return text


def perturbation_text_for(specs: Sequence[Mapping[str, Any]], kg_sentences: Optional[Mapping[str, str]] = None) -> str:
    """Perturbation section for one or more (combinatorial) perturbation specs."""
    if not specs:
        raise ValueError("No perturbation given.")
    return combine_perturbation_blocks(perturbation_block(s, kg_sentences) for s in specs)


def build_source_sentence(
    expr: Sequence[float],
    gene_names: Sequence[str],
    top_k: int = DEFAULT_TOP_K,
) -> str:
    """Format an expression vector into a rank-ordered top-K gene sentence (expr > 0, highest first)."""
    if len(expr) != len(gene_names):
        raise ValueError(f"Expression length ({len(expr)}) does not match gene list ({len(gene_names)}).")
    if top_k < 1:
        raise ValueError("top_k must be >= 1.")
    positive = [
        (float(val), idx, str(gene_names[idx]).upper())
        for idx, val in enumerate(expr)
        if float(val) > 0.0
    ]
    # Highest expression first; preserve deterministic tie ordering by index.
    positive.sort(key=lambda item: (-item[0], item[1]))
    return " ".join(item[2] for item in positive[:top_k])


def mean_shift_baseline(
    ctrl_expr: Sequence[float],
    gene_names: Sequence[str],
    mean_deltas: Mapping[str, float],
) -> List[float]:
    """``max(0, control + mean_delta_global)`` per gene (model card, "Input Expression Preprocessing")."""
    lookup = {str(k).upper(): float(v) for k, v in mean_deltas.items()}
    return [max(0.0, float(c) + lookup.get(str(g).upper(), 0.0)) for g, c in zip(gene_names, ctrl_expr)]


def build_prompt(
    perturbation_text: str,
    gene_names: Sequence[str],
    ctrl_expr: Sequence[float],
    baseline: Sequence[float],
    top_k: int = DEFAULT_TOP_K,
) -> str:
    """Assemble the exact fixed CellGemma perturbation prompt template."""
    pert = str(perturbation_text or "").strip()
    if not pert:
        raise ValueError("Perturbation metadata text cannot be empty.")
    for forbidden in _FORBIDDEN_PROMPT_TOKENS:
        if forbidden in pert:
            raise ValueError(f"Perturbation text must not contain {forbidden!r}.")
    source_sent = build_source_sentence(ctrl_expr, gene_names, top_k=top_k)
    if not source_sent:
        raise ValueError("Baseline control cell has no positively expressed genes (> 0).")
    mean_sent = build_source_sentence(baseline, gene_names, top_k=top_k)
    return (
        f"{PROMPT_INSTRUCTION}\n\n"
        f"{pert}\n\n"
        f"Source: {source_sent}\n\n"
        f"Mean Global prediction: {mean_sent}\n"
        "Target: "
    )


def wrap_gemma4_turn(prompt: str) -> str:
    """Wrap a formatted prompt in Gemma 4 turn tokens (tokenize with add_special_tokens=False)."""
    return f"<bos><|turn>user\n{prompt}<turn|>\n<|turn>model\n"


def validate_prompt(prompt: str) -> str:
    """Verify a raw prompt conforms to CellGemma's strict non-conversational layout."""
    text = str(prompt or "")
    if not text.strip():
        raise ValueError("Prompt cannot be empty.")
    for forbidden in _FORBIDDEN_PROMPT_TOKENS:
        if forbidden in text:
            raise ValueError(f"CellGemma prompts must not contain {forbidden!r}.")
    if not text.startswith(PROMPT_INSTRUCTION):
        raise ValueError("CellGemma prompt must start with the exact official instruction preamble.")
    i_src = text.find("\nSource:")
    i_mean = text.find("\nMean Global prediction:")
    i_tgt = text.find("\nTarget:")
    if i_src < 0 or i_mean < 0 or i_tgt < 0 or not (i_src < i_mean < i_tgt):
        raise ValueError(
            "CellGemma prompt sections must appear in order: preamble -> perturbation -> 'Source:' -> "
            "'Mean Global prediction:' -> 'Target:'."
        )
    return text


def parse_output_sentence(
    sentence: str,
    valid_genes: Optional[Iterable[str]] = None,
) -> Tuple[List[str], List[str]]:
    """Split Stage-1 output text into ranked upregulated (+GENE) and downregulated (-GENE) lists.

    Preserves rank order (earliest = largest residual magnitude), drops tokens outside the dataset's gene
    list, and keeps a gene's first mention only (as the official Space does), so a gene never gets two
    decoder rows or appears both up and down.
    """
    up, down, _order = parse_output_tokens(sentence, valid_genes)
    return up, down


def parse_output_tokens(
    sentence: str,
    valid_genes: Optional[Iterable[str]] = None,
) -> Tuple[List[str], List[str], List[Tuple[str, str]]]:
    """Like :func:`parse_output_sentence`, plus the emission order as ``[(sign, GENE), ...]``."""
    allowed = {str(g).upper() for g in valid_genes} if valid_genes is not None else None
    up: List[str] = []
    down: List[str] = []
    order: List[Tuple[str, str]] = []
    seen = set()
    for raw_tok in str(sentence or "").split():
        if len(raw_tok) < 2 or raw_tok[0] not in ("+", "-"):
            continue
        gene = raw_tok[1:].strip().strip(",;.").upper()
        if not gene or not _GENE_SYMBOL_RE.match(gene):
            continue
        if allowed is not None and gene not in allowed:
            continue
        if gene in seen:
            continue
        seen.add(gene)
        if raw_tok[0] == "+":
            up.append(gene)
        else:
            down.append(gene)
        order.append((raw_tok[0], gene))
    return up, down, order


def decoder_feature_rows(
    up: Sequence[str],
    down: Sequence[str],
    truncated: bool = False,
) -> List[Tuple[str, List[float]]]:
    """Stage-2 ExpressionDecoder features per emitted gene: ``[is_up, rank, n_up, n_down] + task one-hot``.

    ``rank`` is the 0-based position within its own list. For a list cut off at max_new_tokens the list
    lengths are floored at :data:`TRUNCATED_LIST_FLOOR` (official Space behaviour).
    """
    n_up = float(max(len(up), TRUNCATED_LIST_FLOOR) if truncated else len(up))
    n_down = float(max(len(down), TRUNCATED_LIST_FLOOR) if truncated else len(down))
    rows: List[Tuple[str, List[float]]] = []
    for is_up, genes in ((1.0, up), (0.0, down)):
        for rank, gene in enumerate(genes):
            rows.append((gene, [is_up, float(rank), n_up, n_down] + MEAN_GLOBAL_TASK_ONE_HOT))
    return rows


def parse_control_expression(raw: Any, cell_idx: int = 0) -> Dict[str, float]:
    """Parse a user-supplied baseline cell expression profile into ``{GENE_UPPER: float}``.

    Supported shapes:
      * dict mapping ``{gene: expression}``
      * dict ``{"genes": [...], "expression": [...]}``
      * dict ``{"genes": [...], "predicted_expression": [...]}`` (CellGemma output chaining!)
      * dict ``{"genes": [...], "control_expression": [...]}``
      * dict ``{"genes": [...], "cells": [{"expression": [...]}]}`` (controls_sample.json shape)
      * JSON string of any of the above
      * CSV / TSV text with ``gene,expression`` (or ``gene\\texpression``) rows, or ``GENE value`` lines
    """
    if raw is None or raw == "":
        raise ValueError("Control expression input is empty.")

    data = raw
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            raise ValueError("Control expression input is empty.")
        if stripped[0] in ("{", "["):
            try:
                data = json.loads(stripped)
            except ValueError as exc:
                raise ValueError(f"Invalid JSON in control_expression: {exc}") from None
        else:
            return _parse_delimited_expression(stripped)

    if isinstance(data, dict):
        if "genes" in data and isinstance(data["genes"], list):
            genes = data["genes"]
            vec = None
            for key in ("expression", "predicted_expression", "control_expression", "values"):
                if isinstance(data.get(key), list):
                    vec = data[key]
                    break
            if vec is None and isinstance(data.get("cells"), list) and data["cells"]:
                if not 0 <= cell_idx < len(data["cells"]):
                    raise ValueError(f"cell_idx {cell_idx} out of range (0..{len(data['cells']) - 1}).")
                cell = data["cells"][cell_idx]
                if isinstance(cell, dict) and isinstance(cell.get("expression"), list):
                    vec = cell["expression"]
            if vec is None:
                raise ValueError("Expression JSON with 'genes' must include 'expression', 'predicted_expression', or 'cells'.")
            if len(genes) != len(vec):
                raise ValueError(f"Length mismatch: {len(genes)} genes vs {len(vec)} expression values.")
            return _clean_gene_map(zip(genes, vec))

        # Direct {GENE: float} mapping
        if not data:
            raise ValueError("Control expression mapping is empty.")
        return _clean_gene_map(data.items())

    if isinstance(data, list):
        pairs = []
        for row in data:
            if isinstance(row, dict):
                g = row.get("gene") or row.get("symbol") or row.get("name")
                v = row.get("expression")
                if v is None:
                    v = row.get("predicted_expr")
                if v is None:
                    v = row.get("predicted")
                if v is None:
                    v = row.get("value")
                if g is not None and v is not None:
                    pairs.append((g, v))
            elif isinstance(row, (list, tuple)) and len(row) >= 2:
                pairs.append((row[0], row[1]))
        if not pairs:
            raise ValueError("Could not read (gene, expression) pairs from list.")
        return _clean_gene_map(pairs)

    raise ValueError("Unsupported control_expression format; provide JSON or CSV/TSV gene expression.")


def _clean_gene_map(items: Iterable[Tuple[Any, Any]]) -> Dict[str, float]:
    out: Dict[str, float] = {}
    for raw_gene, raw_val in items:
        sym = normalize_gene_symbol(str(raw_gene))
        try:
            val = float(raw_val)
        except (TypeError, ValueError):
            raise ValueError(f"Expression value for {sym} must be numeric, got {raw_val!r}.") from None
        if not math.isfinite(val):
            raise ValueError(f"Expression value for {sym} must be finite.")
        if val < 0:
            raise ValueError(f"Expression value for {sym} must be non-negative (log1p-normalized counts >= 0).")
        out[sym] = val
    if not out:
        raise ValueError("Control expression profile contains no genes.")
    return out


def _parse_delimited_expression(text: str) -> Dict[str, float]:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    if not lines:
        raise ValueError("Control expression table is empty.")
    delimiter = "\t" if "\t" in lines[0] else ("," if "," in lines[0] else None)
    rows: List[List[str]]
    if delimiter:
        rows = list(csv.reader(io.StringIO("\n".join(lines)), delimiter=delimiter))
    else:
        rows = [ln.split() for ln in lines]

    if not rows:
        raise ValueError("Control expression table is empty.")

    # Detect header row
    gene_col, expr_col, start = 0, 1, 0
    first = [c.strip().lower() for c in rows[0]]
    if len(first) >= 2 and first[0] in ("gene", "gene_symbol", "symbol", "hgnc", "gene_name", "name"):
        start = 1
        for preferred in ("expression", "predicted_expr", "predicted", "control_expr", "expr", "value", "log1p"):
            if preferred in first:
                expr_col = first.index(preferred)
                break
    elif len(first) >= 2:
        try:
            float(first[1])
        except ValueError:
            # Non-numeric second column on row 0 -> treat as header
            start = 1

    pairs: List[Tuple[str, str]] = []
    for row in rows[start:]:
        if len(row) <= max(gene_col, expr_col):
            continue
        g = row[gene_col].strip()
        v = row[expr_col].strip()
        if not g or not v:
            continue
        pairs.append((g, v))
    if not pairs:
        raise ValueError("No valid gene,expression rows found in control_expression.")
    return _clean_gene_map(pairs)


def looks_like_cellgemma_prompt(text: str) -> bool:
    """True when ``text`` matches CellGemma's structured prompt layout."""
    if not text:
        return False
    return (
        "Source:" in text
        and "Mean Global prediction:" in text
        and "Target:" in text
    )


def looks_like_residual_deg_text(text: str) -> bool:
    """True when ``text`` is predominantly CellGemma Stage-1 ``+GENE`` / ``-GENE`` tokens."""
    tokens = str(text or "").strip().split()
    if len(tokens) < 2:
        return False
    sample = tokens[:100]
    hits = sum(
        1 for tok in sample
        if len(tok) >= 2 and tok[0] in ("+", "-") and _GENE_SYMBOL_RE.match(tok[1:])
    )
    return hits >= 2 and (hits / len(sample)) >= 0.7


def extract_smiles_from_prompt(text: str) -> Optional[Tuple[str, str]]:
    """Extract ``(drug_name, smiles)`` from a CellGemma drug prompt if present."""
    if not text:
        return None
    m_smi = re.search(r"^\s*Drug SMILES:\s*(\S+)\s*$", text, flags=re.MULTILINE)
    if not m_smi:
        return None
    smi = m_smi.group(1).strip()
    m_name = re.search(r"^\s*Drug name:\s*(.+?)\s*$", text, flags=re.MULTILINE)
    name = m_name.group(1).strip() if m_name else "drug"
    return name, smi


def perturbation_label(params: Mapping[str, Any]) -> str:
    """Short human label for a request (job lists, add-on titles, CSV file names)."""
    try:
        kind = normalize_kind(params.get("perturbation_type") or params.get("kind"))
    except ValueError:
        kind = "other"
    extra = params.get("perturbations") if isinstance(params.get("perturbations"), list) else []
    if kind == "drug":
        names = [str(params.get("drug_name") or "Compound").strip()]
        names += [str(p.get("drug_name") or "Compound").strip() for p in extra if isinstance(p, dict)]
        conc = params.get("concentration") or params.get("concentration_um")
        dose = f" · {format_concentration(conc, params.get('concentration_unit') or 'uM')}" if conc not in (None, "") else ""
        try:
            return " + ".join(names) + (dose if len(names) == 1 else "")
        except ValueError:
            return " + ".join(names)
    genes = params.get("gene") or params.get("target_gene") or params.get("cytokine") or ""
    gene_txt = " + ".join(normalize_target_genes(genes)) if genes else ""
    if kind == "crispr":
        return f"CRISPRi {gene_txt}".strip()
    if kind == "cytokine":
        return f"Cytokine {gene_txt}".strip()
    if kind == "clinical":
        return " ".join(str(params.get("treatment") or params.get("description") or "Clinical treatment").split())[:80]
    return " ".join(str(params.get("description") or params.get("perturbation_text") or "Custom perturbation").split())[:80]
