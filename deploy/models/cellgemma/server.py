"""CellGemma (google/cellgemma-e4b, Apache-2.0): predicts how a single cell's transcriptome responds to a
perturbation in two stages, following Google DeepMind's published pipeline:
  * https://deepmind.google/models/gemma/cellgemma/
  * https://gemma.ai/models/cellgemma/inference/#2-format-perturbation-prompts
  * the model card's "Best Practices" and the reference engine of the official Space (google/cellgemma)

1. The language model (Gemma 4 E4B) reads the baseline cell as a ranked gene list (``Source:``) plus the
   dataset-wide mean-shift prediction (``Mean Global prediction:``) and writes the residual differentially
   expressed genes as ranked ``+GENE`` / ``-GENE`` tokens.
2. A small dataset-specific ExpressionDecoder (``decoders/<dataset>/``) turns that ranked list into
   continuous expression and log-fold-change values.

POST /biology/google/cellgemma/predict
  {"dataset": "tahoe",
   "perturbation_type": "drug", "drug_name": "Panobinostat", "smiles": "Cc1[nH]c2...", "concentration": "0.5 uM",
   # or "crispr"   + "gene": "MYC" (combinations: "MYC+DNMT1")
   #    "cytokine" + "gene": "IFNG" (gene symbol of the cytokine; combinations "IFNG+TNF")
   #    "clinical" + "treatment": "Pembrolizumab"
   #    "other"    + "description": "..." (written as is)
   # combinatorial perturbations of any kind: "perturbations": [{...}, {...}] (each written out in full)
   # baseline cell, one of:
   "cell_index": 0,                                     # a control cell from controls_sample.json (tahoe, k562)
   "control_expression": {"GAPDH": 5.1, ...} or "GAPDH 5.1\\nACTB 4.8",   # log1p-normalised pseudobulk values
   "temperature": 0.7, "max_new_tokens": 2048, "seed": 42, "decode": true, "top_n": 50,
   "return_prompt": true, "all_genes": true}
-> {"up_genes": [...], "down_genes": [...], "raw_output": "+GENE -GENE ...", "truncated": false,
    "changes": [{"gene": "MYC", "direction": "down", "rank": 0, "emit_rank": 1, "control": 3.2, "mean_baseline": 3.0,
                 "mean_shift": -0.2, "residual": -1.1, "predicted": 1.9, "lfc": -1.3, ...}, ...],
    "perturbation_text": "...", "cell": {...}, "dataset": "tahoe", "model": "google/cellgemma-e4b", "decoded": true}

POST /biology/google/cellgemma/prompt   same body -> {"prompt": ..., "gemma4_turn": ..., "perturbation_text": ...}
  Builds the exact Stage-1 prompt without running the language model (also while the weights still load).

The preamble, section order, top-1000 ranking and decoder features follow the model card word for word (the card
warns that changing them degrades predictions). Sampling follows the card (temperature 0.7); the token budget
defaults to 8192 for the full ranked list, and smaller budgets that cut the list short are decoded with the Space's correction.
"""
import json
import logging
import os
import re
import threading
import time

from phonos_server import DEVICE, create_app

log = logging.getLogger("cellgemma")

try:
    from fastapi import Body, HTTPException
except ImportError:  # pragma: no cover - unit tests import this module without FastAPI
    Body = lambda default=None: default  # noqa: E731
    HTTPException = RuntimeError

try:  # older shared wrappers have no progress reporting
    from phonos_server import set_progress
except ImportError:  # pragma: no cover
    def set_progress(**_kwargs):
        return None

NAME = os.environ.get("CELLGEMMA_MODEL_ID", "google/cellgemma-e4b")
DATASETS = ("tahoe", "k562", "hepg2", "jurkat", "rpe1", "l1000", "sciplex", "emeraldbay", "norman", "vcc",
            "parse", "dong", "tisch")
KINDS = ("drug", "crispr", "cytokine", "clinical", "other")
_KIND_ALIASES = {"knockdown": "crispr", "crispri": "crispr", "crispra": "crispr", "gene_knockdown": "crispr",
                 "small_molecule": "drug", "custom": "other", "clinical_treatment": "clinical"}
# Model card, "Getting Started": use word for word.
PREAMBLE = ("Examine how the single-cell sample, captured in 'Source:', responds transcriptionally to the perturbation "
            "under the stated experimental conditions. You are given the dataset-wide average prediction in "
            "'Mean Global prediction:' and you need to predict the residual from that mean to the true final expression.")
TOP_K = 1000
FAST = {"enabled": os.environ.get("CELLGEMMA_FAST", "1") not in ("0", "false", "no"), "error": ""}
STATS = {}
MAX_NEW_TOKENS = 8192
DEFAULT_NEW_TOKENS = 2048  # owner 2026-12-12: ~900 strongest genes in ~1/4 of the 8192 time
TRUNCATED_LIST_FLOOR = 550  # official Space: list lengths fed to the decoder when generation hit the budget
TASK_ONE_HOT = [0.0] * 7 + [1.0]  # mean_global residual task
MODEL = {}
CACHE = {"decoders": {}, "controls": None, "kg": None, "mean": {}}
_LOCK = threading.Lock()
_GENE_TOKEN = re.compile(r"(?<![A-Za-z0-9])([+-])([A-Za-z0-9][A-Za-z0-9._\-]*)")
_GENE_RE = re.compile(r"[A-Z0-9][A-Z0-9.\-]{0,30}")
_SMILES_RE = re.compile(r"[A-Za-z0-9@+\-\[\]()=#$%/\\.*:]+")


# ---------------------------------------------------------------------------
# repository files
# ---------------------------------------------------------------------------
def _hf_file(path):
    from huggingface_hub import hf_hub_download

    return hf_hub_download(NAME, path, token=os.environ.get("HF_TOKEN") or None)


def _json_file(path):
    with open(_hf_file(path), encoding="utf-8") as handle:
        return json.load(handle)


def controls():
    with _LOCK:
        if CACHE["controls"] is None:
            CACHE["controls"] = _json_file("controls_sample.json")
    return CACHE["controls"]


def kg_sentences():
    with _LOCK:
        if CACHE["kg"] is None:
            CACHE["kg"] = {str(k).upper(): str(v) for k, v in _json_file("kg_sentences.json").items()}
    return CACHE["kg"]


GIB = 1024 ** 3
WEIGHTS_BYTES = 16 * GIB  # bfloat16 checkpoint
# Host RAM needed to load: bfloat16 weights plus runtime overhead; float32 doubles the weights.
RAM_NEED = {"bfloat16": 18 * GIB, "float32": 34 * GIB, "cuda": 6 * GIB}


def _cached():
    try:
        from huggingface_hub import try_to_load_from_cache

        return isinstance(try_to_load_from_cache(NAME, "config.json"), str)
    except Exception:  # noqa: BLE001
        return False


def cpu_dtype_name():
    name = (os.environ.get("CELLGEMMA_CPU_DTYPE") or "bfloat16").strip().lower()
    return name if name in ("bfloat16", "float32") else "bfloat16"


def load():
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer

    from phonos_server import require_disk, require_memory

    gpu = DEVICE == "cuda" and torch.cuda.is_available()
    if gpu:
        dtype, device_map, need = torch.bfloat16, "auto", RAM_NEED["cuda"]
    else:
        # bfloat16 on CPU halves the memory of float32 (about 18 instead of 34 GB) at a small speed cost.
        name = cpu_dtype_name()
        dtype, device_map, need = getattr(torch, name), None, RAM_NEED[name]
        torch.set_num_threads(int(os.environ.get("CELLGEMMA_CPU_THREADS") or max(1, (os.cpu_count() or 2) - 1)))
    # Checks first, so a machine that is too small gets an error message instead of freezing.
    require_memory(need, f"CellGemma ({'GPU' if gpu else cpu_dtype_name() + ' on CPU'})")
    if not _cached():
        require_disk(os.environ.get("HF_HOME") or "/cache", WEIGHTS_BYTES + 2 * GIB, "Downloading CellGemma")
    set_progress(phase="downloading", detail=f"{NAME} (~16 GB)")
    MODEL["tok"] = AutoTokenizer.from_pretrained(NAME, token=os.environ.get("HF_TOKEN") or None)
    set_progress(phase="loading", detail="Loading weights")
    MODEL["model"] = AutoModelForCausalLM.from_pretrained(
        NAME, dtype=dtype, device_map=device_map, low_cpu_mem_usage=True,
        token=os.environ.get("HF_TOKEN") or None).eval()
    set_progress(phase="loading", detail="Loading sample cells, knowledge-graph sentences and decoders")
    controls()
    kg_sentences()
    for ds in ("tahoe", "k562"):
        load_decoder(ds)
    set_progress(phase="ready")


# ---------------------------------------------------------------------------
# inputs
# ---------------------------------------------------------------------------
def _number(body, key, default, low, high, cast=float):
    value = body.get(key)
    if value in (None, ""):
        return default
    try:
        value = cast(float(value))
    except (TypeError, ValueError):
        raise ValueError(f"'{key}' must be a number.") from None
    if not low <= value <= high:
        raise ValueError(f"'{key}' must be between {low} and {high}.")
    return value


def _text(body, key, limit=400):
    return " ".join(str(body.get(key) or "").split())[:limit]


def _concentration(value):
    """Explicit units as the card asks; bare numbers are micromolar, written like the official helper."""
    if value in (None, ""):
        return ""
    if isinstance(value, (int, float)):
        if value <= 0:
            raise ValueError("Concentration must be greater than zero.")
        return f"{float(value)} uM"
    value = " ".join(str(value).split())
    match = re.fullmatch(r"([0-9]*\.?[0-9]+(?:[eE][-+]?[0-9]+)?)\s*([A-Za-zµμ/%]{1,16})?", value)
    if not match:
        raise ValueError(f"Concentration {value!r} is not a number with a unit, e.g. 0.5 uM.")
    if float(match.group(1)) <= 0:
        raise ValueError("Concentration must be greater than zero.")
    return f"{match.group(1)} {match.group(2)}" if match.group(2) else f"{float(match.group(1))} uM"


def _genes(value):
    genes = []
    for part in re.split(r"[,;+\s]+", str(value or "").upper()):
        if part and part not in genes:
            if not _GENE_RE.fullmatch(part):
                raise ValueError(f"'{part}' is not an HGNC gene symbol (e.g. MYC).")
            genes.append(part)
    return genes


def kg_block(gene, label):
    sentence = kg_sentences().get(gene, "").strip()
    if not sentence:
        raise ValueError(f"{gene} has no knowledge-graph sentence in kg_sentences.json; CellGemma describes "
                         f"{label} genes by that sentence, not by the bare symbol. Check the symbol (human, HGNC).")
    return sentence


def perturbation_text(spec):
    """One perturbation in the card's format ("Describing Perturbations")."""
    kind = spec["type"]
    if kind == "drug":
        if not spec.get("smiles"):
            raise ValueError("A drug perturbation needs 'smiles'.")
        if not _SMILES_RE.fullmatch(spec["smiles"]):
            raise ValueError("'smiles' is not a valid single-line SMILES string.")
        if not spec.get("concentration"):
            raise ValueError("A drug perturbation needs 'concentration' with units, e.g. 0.5 uM.")
        name = spec.get("drug_name") or "Compound"
        return f"Drug name: {name}\nDrug SMILES: {spec['smiles']}\nConcentration: {spec['concentration']}"
    if kind in ("crispr", "cytokine"):
        genes = _genes(spec.get("gene"))
        if not genes:
            raise ValueError("Give the gene as an HGNC symbol, e.g. MYC (cytokines: IFNG for IFN-γ).")
        blocks = []
        for gene in genes:
            sentence = kg_block(gene, "knocked-down" if kind == "crispr" else "cytokine")
            if kind == "crispr":
                blocks.append(f"Gene knockdown: {sentence}")
            else:  # gene symbol followed by its sentence; kg entries already open with the symbol
                blocks.append(sentence if sentence.split(None, 1)[0].upper() == gene else f"{gene}\n{sentence}")
        return "\n\n".join(blocks)
    if kind == "clinical":
        name = spec.get("treatment") or spec.get("description") or ""
        if not name:
            raise ValueError("Give the clinical treatment's name in 'treatment'.")
        return name
    text = spec.get("description") or ""
    if not text:
        raise ValueError("Describe the perturbation in 'description'.")
    return text


def _kind(value):
    kind = str(value or "drug").strip().lower()
    kind = _KIND_ALIASES.get(kind, kind)
    if kind not in KINDS:
        raise ValueError(f"'perturbation_type' must be one of: {', '.join(KINDS)}.")
    return kind


def _spec_from(body):
    for key in ("description", "treatment", "drug_name"):
        if any(bad in str(body.get(key) or "") for bad in ("<|think|>", "<|turn>", "<turn|>")):
            raise ValueError("Perturbation text must not contain chat or thinking tokens.")
    return {"type": _kind(body.get("perturbation_type")), "drug_name": _text(body, "drug_name", 120),
            "smiles": re.sub(r"\s+", "", str(body.get("smiles") or body.get("drug_smiles") or ""))[:1000],
            "concentration": _concentration(body.get("concentration", body.get("concentration_um"))),
            "gene": _text(body, "gene", 200) or _text(body, "target_gene", 200),
            "treatment": _text(body, "treatment", 300),
            "description": " ".join(str(body.get("description") or "").split())[:4000]}


def parse_expression(value):
    """``{"GENE": value}``, ``{"genes": [...], "expression": [...]}`` or text lines ``GENE value`` -> dict."""
    if isinstance(value, str) and value.strip()[:1] in ("{", "["):
        try:
            value = json.loads(value)
        except ValueError as exc:
            raise ValueError(f"'control_expression' is not valid JSON: {exc}") from None
    if isinstance(value, dict) and isinstance(value.get("genes"), list):
        vec = next((value[k] for k in ("expression", "predicted_expression", "control_expression", "values")
                    if isinstance(value.get(k), list)), None)
        if vec is None and isinstance(value.get("cells"), list) and value["cells"]:
            vec = value["cells"][0].get("expression") if isinstance(value["cells"][0], dict) else None
        if vec is None or len(vec) != len(value["genes"]):
            raise ValueError("'control_expression' with 'genes' needs an equally long 'expression' list.")
        items = zip(value["genes"], vec)
    elif isinstance(value, dict):
        items = value.items()
    elif isinstance(value, list):
        items = [(r.get("gene"), r.get("expression", r.get("predicted", r.get("value")))) if isinstance(r, dict)
                 else (r[0], r[1]) for r in value if isinstance(r, (dict, list, tuple))]
    else:
        items = []
        for line in str(value or "").splitlines():
            parts = [p for p in re.split(r"[\s,;\t]+", line.strip()) if p]
            if len(parts) >= 2 and not line.lstrip().startswith("#"):
                items.append((parts[0], parts[1]))
    out = {}
    for gene, number in items:
        try:
            num = float(number)
        except (TypeError, ValueError):
            continue  # header rows and text columns
        if num < 0 or num != num:
            raise ValueError(f"Expression of {gene} must be a non-negative log1p value.")
        out[str(gene).strip().upper()] = num
    if not out:
        raise ValueError("'control_expression' has no 'GENE value' pairs.")
    return out


def parse(body):
    dataset = _text(body, "dataset", 30).lower() or "tahoe"
    if dataset not in DATASETS:
        raise ValueError(f"'dataset' must be one of: {', '.join(DATASETS)}.")
    perturbations = body.get("perturbations")
    if isinstance(perturbations, list) and perturbations:  # combinatorial: each written out in sequence
        specs = [_spec_from(p) for p in perturbations if isinstance(p, dict)][:6]
    else:
        specs = [_spec_from(body)]
    control = None
    if body.get("control_expression") not in (None, "", {}):
        control = parse_expression(body["control_expression"])
    seed = body.get("seed")
    return {
        "dataset": dataset,
        "perturbations": specs,
        "control": control,
        "cell_index": _number(body, "cell_index", _number(body, "cell_idx", 0, 0, 100000, int), 0, 100000, int),
        "temperature": _number(body, "temperature", 0.7, 0.0, 2.0),
        "max_new_tokens": _number(body, "max_new_tokens", DEFAULT_NEW_TOKENS, 32, MAX_NEW_TOKENS, int),
        "seed": None if seed in (None, "") else _number(body, "seed", 0, 0, 2 ** 31 - 1, int),
        "decode": str(body.get("decode", True)).lower() not in ("0", "false", "no"),
        "top_n": _number(body, "top_n", 50, 1, 2000, int),
        # compiled generation with a static KV cache (faster on a GPU); "fast": false forces the plain loop
        "fast": str(body.get("fast", True)).lower() not in ("0", "false", "no"),
    }


# ---------------------------------------------------------------------------
# prompt (model card)
# ---------------------------------------------------------------------------
def top_genes(values, genes, k=TOP_K):
    """Genes sorted by value, descending, positive values only, top k (model card ``top_genes``)."""
    order = sorted(range(len(genes)), key=lambda i: values[i], reverse=True)
    ranked = [genes[i] for i in order if values[i] > 0]
    return " ".join(ranked[:k])


def mean_delta(dataset):
    """The decoder's ``mean_delta_global.json`` as ``{GENE: value}``."""
    if dataset in CACHE["mean"]:
        return CACHE["mean"][dataset]
    data = _json_file(f"decoders/{dataset}/mean_delta_global.json")
    if isinstance(data, dict) and "genes" in data and ("values" in data or "mean_delta" in data):
        out = dict(zip([str(g).upper() for g in data["genes"]], data.get("values") or data.get("mean_delta")))
    elif isinstance(data, dict):
        out = {str(k).upper(): float(v) for k, v in data.items() if isinstance(v, (int, float))}
    elif isinstance(data, list):
        genes = controls().get(dataset, {}).get("genes") or []
        if len(genes) != len(data):
            raise RuntimeError("mean_delta_global.json is a list that does not match the dataset's gene list.")
        out = dict(zip([str(g).upper() for g in genes], data))
    else:
        raise RuntimeError("Unrecognised mean_delta_global.json format.")
    CACHE["mean"][dataset] = out
    return out


def baseline_cell(spec):
    """``(genes, ctrl_expr)`` for the baseline cell; ``spec["cell_info"]`` gets its id and cell line."""
    block = controls().get(spec["dataset"]) or {}
    if spec["control"] is not None:
        # The dataset's gene universe, so the mean-shift baseline and the decoder see every gene they know;
        # genes the profile leaves out count as not expressed.
        universe = ([str(g).upper() for g in block.get("genes") or []] or list(mean_delta(spec["dataset"]))
                    or list(spec["control"]))  # no gene list known: the profile's own genes
        known = set(universe)
        genes = universe + [g for g in spec["control"] if g not in known]
        matched = sum(1 for g, v in spec["control"].items() if g in known and v > 0)
        spec["cell_info"] = {"source": "user", "cell_id": "user-provided", "cell_line": "",
                             "profile_genes": len(spec["control"]), "matched_genes": matched}
        if matched == 0:
            raise ValueError(f"None of the profile's expressed genes is in the '{spec['dataset']}' gene list; "
                             "use uppercase HGNC symbols and log1p-normalised values.")
        if matched < 200:
            spec.setdefault("warnings", []).append(
                f"Only {matched} expressed genes of the profile match the '{spec['dataset']}' gene list; "
                "CellGemma expects up to 1,000 ranked genes.")
        return genes, [spec["control"].get(g, 0.0) for g in genes]
    if not block:
        raise ValueError(f"The repository has no sample control cells for '{spec['dataset']}' (only tahoe and k562); "
                         "send 'control_expression' instead (log1p-normalised pseudobulk values per gene).")
    cells = block.get("cells") or []
    if not cells:
        raise ValueError("No sample control cells available.")
    if spec["cell_index"] >= len(cells):
        raise ValueError(f"'cell_index' must be below {len(cells)} for '{spec['dataset']}'.")
    cell = cells[spec["cell_index"]]
    spec["cell_info"] = {"source": "sample", "cell_index": spec["cell_index"], "cells_available": len(cells),
                         "cell_id": str(cell.get("cell_id") or cell.get("id") or "") if isinstance(cell, dict) else "",
                         "cell_line": str((cell.get("cell_line") if isinstance(cell, dict) else "")
                                          or block.get("cell_line") or ""),
                         "cell_line_id": str(block.get("cell_line_id") or "")}
    genes = [str(g).upper() for g in block.get("genes") or []]
    expr = cell.get("expression") if isinstance(cell, dict) else cell
    if isinstance(expr, dict):
        genes = [str(g).upper() for g in expr]
        expr = list(expr.values())
    if len(genes) != len(expr):
        raise RuntimeError("Control cell expression and gene list differ in length.")
    return genes, [float(v) for v in expr]


def build_prompt(spec, genes, ctrl, mean_vec):
    baseline = [max(0.0, c + mean_vec.get(g, 0.0)) for g, c in zip(genes, ctrl)]
    perturbation = "\n\n".join(perturbation_text(p) for p in spec["perturbations"])
    spec["perturbation_text"] = perturbation
    prompt = (f"{PREAMBLE}\n\n{perturbation}\n\nSource: {top_genes(ctrl, genes)}\n\n"
              f"Mean Global prediction: {top_genes(baseline, genes)}\nTarget: ")
    return prompt, baseline


def wrap(prompt):
    return f"<bos><|turn>user\n{prompt}<turn|>\n<|turn>model\n"


def parse_genes(text, known=None):
    """``+GENE -GENE ...`` -> (up, down), ranked, first mention wins, unknown genes dropped if a list is given."""
    up, down, seen = [], [], set()
    for sign, gene in _GENE_TOKEN.findall(text or ""):
        gene = gene.upper()
        if gene in seen or (known is not None and gene not in known):
            continue
        seen.add(gene)
        (up if sign == "+" else down).append(gene)
    return up, down


# ---------------------------------------------------------------------------
# stage 2: expression decoder (model card ExpressionDecoder, unchanged)
# ---------------------------------------------------------------------------
def _decoder_class():
    import torch
    from torch import nn

    class ExpressionDecoder(nn.Module):
        def __init__(self, input_dim, hidden_dims, max_exp_arg=88.0):
            super().__init__()
            self.input_dim = input_dim
            self.max_exp_arg = max_exp_arg
            self.bn0 = nn.BatchNorm1d(input_dim + 1)
            layers, d = [self.bn0], input_dim + 1
            for h in hidden_dims:
                layers += [nn.Linear(d, h), nn.ReLU()]
                d = h
            self.mlp = nn.Sequential(*layers, nn.Linear(d, 1))

        def forward(self, features, control_expression):
            eps, ctrl = 1e-6, control_expression.view(-1, 1)
            x = self.mlp(torch.cat([features, ctrl], dim=1))
            ctrl_safe = ctrl - torch.where(x >= 0, eps, -eps)
            exp_term = (x / ctrl_safe).clamp(max=self.max_exp_arg)
            neg_delta = ctrl_safe * (torch.exp(exp_term) - 1.0)
            return torch.where(x > 0, x, neg_delta) + eps

    return ExpressionDecoder


def load_decoder(dataset):
    with _LOCK:
        if dataset in CACHE["decoders"]:
            return CACHE["decoders"][dataset]
    from safetensors.torch import load_file

    cfg = _json_file(f"decoders/{dataset}/config.json")
    decoder = _decoder_class()(int(cfg["input_dim"]), list(cfg["hidden_dims"]))
    decoder.load_state_dict(load_file(_hf_file(f"decoders/{dataset}/model.safetensors")))
    decoder = decoder.eval()
    with _LOCK:
        CACHE["decoders"][dataset] = decoder
    return decoder


def decoder_features(up, down, truncated=False):
    """Per-gene features from the card: [is_up, rank, n_up, n_down] + task one-hot (mean-global residual)."""
    n_up = float(max(len(up), TRUNCATED_LIST_FLOOR) if truncated else len(up))
    n_down = float(max(len(down), TRUNCATED_LIST_FLOOR) if truncated else len(down))
    rows = []
    for genes, is_up in ((up, 1.0), (down, 0.0)):
        for rank, gene in enumerate(genes):
            rows.append((gene, [is_up, float(rank), n_up, n_down] + TASK_ONE_HOT))
    return rows


def run_decoder(decoder, features, ctrl_values):
    import torch

    with torch.no_grad():
        out = decoder(torch.tensor(features, dtype=torch.float32), torch.tensor(ctrl_values, dtype=torch.float32))
    return out.cpu().flatten().tolist()


def gene_rows(up, down, genes, ctrl, baseline, residual_by_gene):
    """Every emitted gene, up list then down list: untreated, mean-shift and predicted log expression, residual, LFC.

    ``baseline``/``global_mean`` are kept for older callers (= ``control``/``mean_baseline``).
    """
    index = {g: i for i, g in enumerate(genes)}
    rank_of = {g: r for r, g in enumerate(up)}
    rank_of.update({g: r for r, g in enumerate(down)})
    up_set = set(up)
    rows = []
    for gene in up + down:
        i = index.get(gene)
        if i is None:
            continue
        residual = residual_by_gene.get(gene, 0.0)
        predicted = baseline[i] + residual
        rows.append({"gene": gene, "direction": "up" if gene in up_set else "down", "rank": rank_of[gene],
                     "control": round(ctrl[i], 4), "mean_baseline": round(baseline[i], 4),
                     "mean_shift": round(baseline[i] - ctrl[i], 4), "residual": round(residual, 4),
                     "predicted": round(predicted, 4), "lfc": round(predicted - ctrl[i], 4),
                     "baseline": round(ctrl[i], 4), "global_mean": round(baseline[i], 4)})
    return rows


# ---------------------------------------------------------------------------
def generate(prompt, spec):
    """Stage 1 exactly as the card: Gemma 4 turn, add_special_tokens=False, stop at EOS or <turn|>."""
    import torch

    tok, model = MODEL["tok"], MODEL["model"]
    enc = tok(wrap(prompt), return_tensors="pt", add_special_tokens=False)
    device = next(model.parameters()).device
    enc = {k: v.to(device) for k, v in enc.items()}
    eos = [tok.eos_token_id]
    turn_end = tok.convert_tokens_to_ids("<turn|>")
    if isinstance(turn_end, int) and turn_end >= 0 and turn_end != tok.unk_token_id:
        eos.append(turn_end)
    kwargs = {"max_new_tokens": spec["max_new_tokens"], "eos_token_id": eos,
              "pad_token_id": tok.pad_token_id if tok.pad_token_id is not None else tok.eos_token_id}
    if spec["temperature"] > 0.01:
        kwargs.update(do_sample=True, temperature=spec["temperature"])
    else:
        kwargs.update(do_sample=False)
    if spec["seed"] is not None:
        torch.manual_seed(spec["seed"])
    # Speed (owner 2026-12-12: "CellGemma so slow on an RTX 6000"): the plain generate loop is bound by Python launching
    # small kernels per token (~22 tokens/s, one CPU core at 100 %, the GPU mostly waiting). A static KV cache lets
    # transformers compile the decoding step (CUDA graphs). If this model or version cannot, fall back once and remember.
    fast = spec.get("fast", True) and FAST["enabled"] and device.type == "cuda"
    t0 = time.time()
    with torch.no_grad():
        out = None
        if fast:
            try:
                out = model.generate(**enc, **kwargs, cache_implementation="static")
            except Exception as exc:  # noqa: BLE001
                FAST.update(enabled=False, error=f"{type(exc).__name__}: {exc}"[:300])
                log.warning("CellGemma: compiled generation failed, using the plain loop from now on: %s", FAST["error"])
                fast = False
        if out is None:
            out = model.generate(**enc, **kwargs)
    STATS.update(last_seconds=round(time.time() - t0, 2), last_tokens=int(out.shape[1] - enc["input_ids"].shape[1]),
                 last_fast=bool(fast), last_prompt_tokens=int(enc["input_ids"].shape[1]))
    new_tokens = out[0, enc["input_ids"].shape[1]:]
    n_new = int(new_tokens.shape[0])
    ended = n_new > 0 and int(new_tokens[-1]) in eos
    return tok.decode(new_tokens, skip_special_tokens=True), n_new, (n_new >= spec["max_new_tokens"] and not ended)


def _prepare(body):
    spec = parse(body)
    genes, ctrl = baseline_cell(spec)
    mean_vec = mean_delta(spec["dataset"])
    prompt, baseline = build_prompt(spec, genes, ctrl, mean_vec)
    return spec, genes, ctrl, baseline, prompt


def prompt_only(body):
    spec, genes, ctrl, _baseline, prompt = _prepare(body)
    return {"prompt": prompt, "gemma4_turn": wrap(prompt), "perturbation_text": spec["perturbation_text"],
            "dataset": spec["dataset"], "cell": spec.get("cell_info") or {}, "warnings": spec.get("warnings", []),
            "expressed_genes": sum(1 for v in ctrl if v > 0), "total_genes": len(genes),
            "prompt_genes": min(TOP_K, sum(1 for v in ctrl if v > 0))}


def infer(body):
    spec, genes, ctrl, baseline, prompt = _prepare(body)
    text, n_new, truncated = generate(prompt, spec)
    up, down = parse_genes(text, known=set(genes))
    result = {"up_genes": up, "down_genes": down, "raw_output": text.strip()[:60000], "dataset": spec["dataset"],
              "prompt_genes": min(TOP_K, sum(1 for v in ctrl if v > 0)), "model": NAME, "decoded": False,
              "count_up": len(up), "count_down": len(down), "cell": spec.get("cell_info") or {},
              "expressed_genes": sum(1 for v in ctrl if v > 0), "total_genes": len(genes), "changes": [],
              "perturbation_text": spec["perturbation_text"], "perturbations": spec["perturbations"],
              "generated_tokens": n_new, "max_new_tokens": spec["max_new_tokens"], "truncated": truncated,
              "generation": {"seconds": STATS.get("last_seconds"), "fast": STATS.get("last_fast"),
                             "prompt_tokens": STATS.get("last_prompt_tokens"),
                             "tokens_per_s": round(n_new / STATS["last_seconds"], 1) if STATS.get("last_seconds") else None,
                             "fast_error": FAST["error"] or None},
              "temperature": spec["temperature"], "seed": spec["seed"], "warnings": list(spec.get("warnings", []))}
    if str(body.get("return_prompt", "")).lower() in ("1", "true", "yes"):
        result["prompt"] = prompt
    residual_by_gene = {}
    if spec["decode"] and (up or down):
        decoder = load_decoder(spec["dataset"])
        rows = decoder_features(up, down, truncated)
        index = {g: i for i, g in enumerate(genes)}
        residual = run_decoder(decoder, [f for _, f in rows], [baseline[index[g]] for g, _ in rows])
        residual_by_gene = {g: r for (g, _), r in zip(rows, residual)}
        result["decoded"] = True
    rows = gene_rows(up, down, genes, ctrl, baseline, residual_by_gene)
    emit_order = {g: n for n, g in enumerate(parse_genes_in_order(text, set(genes)), 1)}
    for row in rows:
        row["emit_rank"] = emit_order.get(row["gene"])
    result["changes"] = sorted(rows, key=lambda r: abs(r["lfc"]), reverse=True)[:spec["top_n"]]
    if str(body.get("all_genes", "")).lower() in ("1", "true", "yes"):
        result["all_genes"] = rows
    if truncated:
        result["warnings"].append(f"The gene list stopped at the {spec['max_new_tokens']}-token budget; the decoder "
                                  "used the Space's correction for cut-off lists. Raise max_new_tokens (8192 matches "
                                  "the model card's evaluation) for the full list.")
    if not up and not down:
        result["note"] = "The model returned no recognised +GENE/-GENE tokens; raise max_new_tokens or try sampling."
    return result


def parse_genes_in_order(text, known):
    """Genes in the order the model wrote them (first mention), for the emit_rank column."""
    order, seen = [], set()
    for _sign, gene in _GENE_TOKEN.findall(text or ""):
        gene = gene.upper()
        if gene in known and gene not in seen:
            seen.add(gene)
            order.append(gene)
    return order


app = create_app("CellGemma", "/biology/google/cellgemma/predict", load, infer)


def _prompt_route(body: dict = Body(None)):  # noqa: B008 - FastAPI reads the JSON body
    try:
        return prompt_only(body or {})
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"{type(exc).__name__}: {exc}") from exc


# A plain ``def`` runs in a worker thread, so a first call that downloads controls/kg does not block health checks.
if app is not None:  # None when unit tests stub the wrapper
    app.post("/biology/google/cellgemma/prompt")(_prompt_route)
