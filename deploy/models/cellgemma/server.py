"""CellGemma (google/cellgemma-e4b, Apache-2.0): predicts how a single cell's transcriptome responds to a
perturbation (a drug at a concentration, a CRISPR knockdown, a cytokine) in two stages, as on the model card:

1. The language model (Gemma 4 E4B, ~8B parameters) reads the baseline cell as a ranked gene list ("cell sentence")
   plus the dataset-wide mean prediction and writes the residual differentially expressed genes as ``+GENE`` /
   ``-GENE`` tokens, ranked.
2. A small dataset-specific decoder (``decoders/<dataset>/`` in the same repository) turns that gene list into
   continuous expression and log-fold-change values.

POST /biology/google/cellgemma/predict
  {"dataset": "tahoe",
   "perturbation_type": "drug", "drug_name": "Panobinostat", "smiles": "Cc1[nH]c2...", "concentration": "0.5 uM",
   # or "perturbation_type": "crispr", "gene": "MYC"   |  "cytokine", "gene": "IFNG"  |  "other", "description": "..."
   # baseline cell, one of:
   "cell_index": 0,                                   # a control cell from the repository's controls_sample.json
   "control_expression": {"GAPDH": 5.1, ...} or "GAPDH 5.1\\nACTB 4.8",   # log1p-normalised pseudobulk values
   "temperature": 0.0, "max_new_tokens": 1024, "decode": true, "top_n": 50}
-> {"up_genes": [...], "down_genes": [...], "raw_output": "+GENE -GENE ...", "prompt_genes": 1000,
    "changes": [{"gene": "MYC", "baseline": 3.2, "predicted": 1.9, "lfc": -1.3, "direction": "down"}, ...],
    "dataset": "tahoe", "model": "google/cellgemma-e4b", "decoded": true}

The prompt template, the preamble and the ranked-list construction follow the model card word for word (the card
warns that changing them degrades predictions). Defaults follow the Hugging Face Space (greedy decoding); the card's
recommended sampling is temperature 0.7.
"""
import json
import os
import re

from phonos_server import DEVICE, create_app

try:  # older shared wrappers have no progress reporting
    from phonos_server import set_progress
except ImportError:  # pragma: no cover
    def set_progress(**_kwargs):
        return None

NAME = os.environ.get("CELLGEMMA_MODEL_ID", "google/cellgemma-e4b")
DATASETS = ("tahoe", "k562", "hepg2", "jurkat", "rpe1", "l1000", "sciplex", "emeraldbay", "norman", "vcc",
            "parse", "dong", "tisch")
# Model card, "Getting Started": use word for word.
PREAMBLE = ("Examine how the single-cell sample, captured in 'Source:', responds transcriptionally to the perturbation "
            "under the stated experimental conditions. You are given the dataset-wide average prediction in "
            "'Mean Global prediction:' and you need to predict the residual from that mean to the true final expression.")
TOP_K = 1000
MAX_NEW_TOKENS = 8192
MODEL = {}
CACHE = {"decoders": {}, "controls": None, "kg": None}
_GENE_TOKEN = re.compile(r"(?<![A-Za-z0-9])([+-])([A-Za-z0-9][A-Za-z0-9._\-]*)")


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
    if CACHE["controls"] is None:
        CACHE["controls"] = _json_file("controls_sample.json")
    return CACHE["controls"]


def kg_sentences():
    if CACHE["kg"] is None:
        try:
            CACHE["kg"] = _json_file("kg_sentences.json")
        except Exception:  # noqa: BLE001 - knockdowns then use the bare symbol
            CACHE["kg"] = {}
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
    value = " ".join(str(value or "").split())
    if not value:
        return ""
    if re.fullmatch(r"[0-9.]+", value):
        value += " uM"  # the card asks for explicit units
    return value


def kg_sentence(gene):
    text = kg_sentences().get(gene) or kg_sentences().get(gene.upper()) or ""
    return str(text).strip()


def perturbation_text(spec):
    """One perturbation block in the card's format."""
    kind = spec.get("type", "drug")
    if kind == "drug":
        name = spec.get("drug_name") or ""
        if not name and not spec.get("smiles"):
            raise ValueError("A drug perturbation needs 'drug_name' or 'smiles'.")
        lines = []
        if name:
            lines.append(f"Drug name: {name}")
        if spec.get("smiles"):
            lines.append(f"Drug SMILES: {spec['smiles']}")
        if spec.get("concentration"):
            lines.append(f"Concentration: {spec['concentration']}")
        return "\n".join(lines)
    if kind in ("crispr", "cytokine"):
        gene = (spec.get("gene") or "").upper()
        if not re.fullmatch(r"[A-Z0-9][A-Z0-9.\-]{0,30}", gene):
            raise ValueError("Give the gene as an HGNC symbol, e.g. MYC.")
        sentence = kg_sentence(gene) or gene
        if kind == "crispr":
            return f"Gene knockdown: {sentence}"
        return f"Cytokine: {gene}\n{sentence}" if sentence != gene else f"Cytokine: {gene}"
    text = spec.get("description") or ""
    if not text:
        raise ValueError("Describe the perturbation in 'description'.")
    return text


def _spec_from(body):
    kind = _text(body, "perturbation_type", 20).lower() or "drug"
    if kind not in ("drug", "crispr", "cytokine", "other"):
        raise ValueError("'perturbation_type' must be drug, crispr, cytokine or other.")
    return {"type": kind, "drug_name": _text(body, "drug_name", 120), "smiles": _text(body, "smiles", 400).replace(" ", ""),
            "concentration": _concentration(body.get("concentration")), "gene": _text(body, "gene", 32),
            "description": _text(body, "description", 2000)}


def parse_expression(value):
    """``{"GENE": value}`` or text lines ``GENE value`` (tab, comma or space separated) -> dict."""
    if isinstance(value, dict):
        items = value.items()
    else:
        items = []
        for line in str(value or "").splitlines():
            parts = [p for p in re.split(r"[\s,;\t]+", line.strip()) if p]
            if len(parts) >= 2:
                items.append((parts[0], parts[1]))
    out = {}
    for gene, number in items:
        try:
            out[str(gene).strip().upper()] = float(number)
        except (TypeError, ValueError):
            continue
    if not out:
        raise ValueError("'control_expression' has no 'GENE value' pairs.")
    return out


def parse(body):
    dataset = _text(body, "dataset", 30).lower() or "tahoe"
    if dataset not in DATASETS:
        raise ValueError(f"'dataset' must be one of: {', '.join(DATASETS)}.")
    perturbations = body.get("perturbations")
    if isinstance(perturbations, list) and perturbations:  # combinatorial: each written out in sequence
        specs = [_spec_from(p) for p in perturbations if isinstance(p, dict)][:4]
    else:
        specs = [_spec_from(body)]
    control = None
    if body.get("control_expression") not in (None, "", {}):
        control = parse_expression(body["control_expression"])
    return {
        "dataset": dataset,
        "perturbations": specs,
        "control": control,
        "cell_index": _number(body, "cell_index", 0, 0, 100000, int),
        "temperature": _number(body, "temperature", 0.0, 0.0, 1.5),
        "max_new_tokens": _number(body, "max_new_tokens", 1024, 32, MAX_NEW_TOKENS, int),
        "decode": str(body.get("decode", True)).lower() not in ("0", "false", "no"),
        "top_n": _number(body, "top_n", 50, 1, 500, int),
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
    """The decoder's ``mean_delta_global.json`` as ``{gene: value}``."""
    data = _json_file(f"decoders/{dataset}/mean_delta_global.json")
    if isinstance(data, dict) and "genes" in data and ("values" in data or "mean_delta" in data):
        return dict(zip([str(g).upper() for g in data["genes"]], data.get("values") or data.get("mean_delta")))
    if isinstance(data, dict):
        return {str(k).upper(): float(v) for k, v in data.items() if isinstance(v, (int, float))}
    if isinstance(data, list):
        genes = controls().get(dataset, {}).get("genes") or []
        if len(genes) != len(data):
            raise RuntimeError("mean_delta_global.json is a list that does not match the dataset's gene list.")
        return dict(zip([str(g).upper() for g in genes], data))
    raise RuntimeError("Unrecognised mean_delta_global.json format.")


def baseline_cell(spec):
    """``(genes, ctrl_expr)`` for the baseline cell; ``spec["cell_info"]`` gets its id and cell line."""
    if spec["control"] is not None:
        genes = list(spec["control"])
        spec["cell_info"] = {"source": "user", "cell_id": "user-provided", "cell_line": ""}
        return genes, [spec["control"][g] for g in genes]
    block = controls().get(spec["dataset"])
    if not block:
        raise ValueError(f"The repository has no sample control cells for '{spec['dataset']}'; "
                         "send 'control_expression' instead (log1p-normalised values per gene).")
    cells = block.get("cells") or []
    if not cells:
        raise ValueError("No sample control cells available.")
    if spec["cell_index"] >= len(cells):
        raise ValueError(f"'cell_index' must be below {len(cells)} for '{spec['dataset']}'.")
    cell = cells[spec["cell_index"]]
    spec["cell_info"] = {"source": "sample", "cell_index": spec["cell_index"], "cells_available": len(cells),
                         "cell_id": str(cell.get("cell_id") or cell.get("id") or "") if isinstance(cell, dict) else "",
                         "cell_line": str((cell.get("cell_line") if isinstance(cell, dict) else "")
                                          or block.get("cell_line") or "")}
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
# stage 2: expression decoder (model card ExpressionDecoder)
# ---------------------------------------------------------------------------
def load_decoder(dataset):
    if dataset in CACHE["decoders"]:
        return CACHE["decoders"][dataset]
    from safetensors.torch import load_file

    cfg = _json_file(f"decoders/{dataset}/config.json")
    state = load_file(_hf_file(f"decoders/{dataset}/model.safetensors"))
    bn_prefix = next((k[: -len("running_mean")] for k in state if k.endswith("running_mean")), None)
    linears = []
    for key, tensor in state.items():
        if key.endswith("weight") and tensor.dim() == 2:
            prefix = key[: -len("weight")]
            numbers = [int(n) for n in re.findall(r"\d+", prefix)] or [0]
            linears.append((numbers, tensor.float(), state.get(prefix + "bias")))
    linears.sort(key=lambda item: item[0])
    if not linears:
        raise RuntimeError(f"Decoder '{dataset}' has no linear layers.")
    decoder = {
        "input_dim": int(cfg.get("input_dim") or linears[0][1].shape[1] - 1),
        "bn": None if bn_prefix is None else {k: state[bn_prefix + k].float() for k in
                                             ("weight", "bias", "running_mean", "running_var") if bn_prefix + k in state},
        "layers": [(w, None if b is None else b.float()) for _, w, b in linears],
    }
    CACHE["decoders"][dataset] = decoder
    return decoder


def decoder_features(up, down):
    """Per-gene features from the card: [is_up, rank, n_up, n_down] + 7 zeros + 1 (mean-global residual task)."""
    rows = []
    for genes, is_up in ((up, 1.0), (down, 0.0)):
        for rank, gene in enumerate(genes):
            rows.append((gene, [is_up, float(rank), float(len(up)), float(len(down))] + [0.0] * 7 + [1.0]))
    return rows


def run_decoder(decoder, features, ctrl_values, eps=1e-6, max_exp_arg=88.0):
    import torch

    x = torch.tensor(features, dtype=torch.float32)
    ctrl = torch.tensor(ctrl_values, dtype=torch.float32).unsqueeze(1)
    h = torch.cat([x, ctrl], dim=1)
    bn = decoder["bn"]
    if bn:
        h = (h - bn["running_mean"]) / torch.sqrt(bn["running_var"] + 1e-5) * bn.get("weight", 1.0) + bn.get("bias", 0.0)
    layers = decoder["layers"]
    for index, (weight, bias) in enumerate(layers):
        h = h @ weight.T + (bias if bias is not None else 0.0)
        if index < len(layers) - 1:
            h = torch.relu(h)
    out = h.squeeze(1)
    c = ctrl.squeeze(1)
    ctrl_safe = c - eps * torch.sign(c)
    ctrl_safe = torch.where(ctrl_safe == 0, torch.full_like(ctrl_safe, eps), ctrl_safe)
    exp_term = (out / ctrl_safe).clamp(max=max_exp_arg)
    neg_delta = ctrl_safe * (torch.exp(exp_term) - 1)
    residual = torch.where(out > 0, out, neg_delta) + eps
    return residual.tolist()


def gene_rows(up, down, genes, ctrl, baseline, residual_by_gene):
    """Every emitted gene: untreated, dataset-mean and predicted log expression, residual and log-fold change."""
    index = {g: i for i, g in enumerate(genes)}
    up_set = set(up)
    rows = []
    for rank, gene in enumerate(up + down):
        i = index.get(gene)
        if i is None:
            continue
        residual = residual_by_gene.get(gene, 0.0)
        predicted = baseline[i] + residual
        rows.append({"gene": gene, "direction": "up" if gene in up_set else "down",
                     "rank": rank if gene in up_set else rank - len(up),
                     "baseline": round(ctrl[i], 4), "global_mean": round(baseline[i], 4),
                     "predicted": round(predicted, 4), "residual": round(residual, 4),
                     "lfc": round(predicted - ctrl[i], 4)})
    return rows


def changes(up, down, genes, ctrl, baseline, residual_by_gene, top_n):
    rows = gene_rows(up, down, genes, ctrl, baseline, residual_by_gene)
    rows.sort(key=lambda r: abs(r["lfc"]), reverse=True)
    return rows[:top_n]


# ---------------------------------------------------------------------------
def generate(prompt, spec):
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
    with torch.no_grad():
        out = model.generate(**enc, **kwargs)
    return tok.decode(out[0, enc["input_ids"].shape[1]:], skip_special_tokens=True)


def infer(body):
    spec = parse(body)
    genes, ctrl = baseline_cell(spec)
    mean_vec = mean_delta(spec["dataset"])
    prompt, baseline = build_prompt(spec, genes, ctrl, mean_vec)
    text = generate(prompt, spec)
    up, down = parse_genes(text, known=set(genes))
    result = {"up_genes": up, "down_genes": down, "raw_output": text.strip()[:20000], "dataset": spec["dataset"],
              "prompt_genes": min(TOP_K, sum(1 for v in ctrl if v > 0)), "model": NAME, "decoded": False,
              "count_up": len(up), "count_down": len(down), "cell": spec.get("cell_info") or {},
              "expressed_genes": sum(1 for v in ctrl if v > 0), "total_genes": len(genes), "changes": []}
    if str(body.get("return_prompt", "")).lower() in ("1", "true", "yes"):
        result["prompt"] = prompt
    residual_by_gene = {}
    if spec["decode"] and (up or down):
        decoder = load_decoder(spec["dataset"])
        rows = decoder_features(up, down)
        index = {g: i for i, g in enumerate(genes)}
        residual = run_decoder(decoder, [f for _, f in rows], [baseline[index[g]] for g, _ in rows])
        residual_by_gene = {g: r for (g, _), r in zip(rows, residual)}
        result["changes"] = changes(up, down, genes, ctrl, baseline, residual_by_gene, spec["top_n"])
        result["decoded"] = True
    if str(body.get("all_genes", "")).lower() in ("1", "true", "yes"):
        result["all_genes"] = gene_rows(up, down, genes, ctrl, baseline, residual_by_gene)
    if not up and not down:
        result["note"] = "The model returned no recognised +GENE/-GENE tokens; raise max_new_tokens or try sampling."
    return result


app = create_app("CellGemma", "/biology/google/cellgemma/predict", load, infer)
