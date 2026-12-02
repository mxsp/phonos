"""DNABERT-2 (zhihan1996/DNABERT-2-117M, Apache-2.0) DNA embeddings.

POST /biology/magics/dnabert2/embeddings  {"sequence": "ACGT..."}  (or "sequences": [...])
-> {"model": ..., "dim": 768, "embeddings": [{"length": L, "mean": [...]}]}
"""
import os

from phonos_server import DEVICE, create_app

NAME = "zhihan1996/DNABERT-2-117M"
MAX_LEN = 10000  # BPE tokens are ~5 bases; ALiBi has no hard limit, this bounds memory
MAX_SEQS = 16
MODEL = {}


def load():
    import torch
    from transformers import AutoModel, AutoTokenizer
    from transformers.models.bert.configuration_bert import BertConfig

    MODEL["tok"] = AutoTokenizer.from_pretrained(NAME, trust_remote_code=True)
    # The repo's remote code defines its own BertConfig, which recent transformers refuse to pair with the model
    # class ("config_class ... not consistent"). Passing the library's BertConfig explicitly is the known fix.
    config = BertConfig.from_pretrained(NAME)
    model = AutoModel.from_pretrained(NAME, trust_remote_code=True, config=config).eval()
    if DEVICE == "cuda":
        model = model.cuda()
    else:
        torch.set_num_threads(max(1, os.cpu_count() or 1))
    MODEL["model"] = model


def clean(seq):
    seq = "".join(str(seq or "").split()).upper().replace("U", "T")
    if not seq or set(seq) - set("ACGTN"):
        raise ValueError("Sequences must be DNA (A, C, G, T, N).")
    if len(seq) > MAX_LEN:
        raise ValueError(f"Sequence too long (max {MAX_LEN} bases).")
    return seq


def collect(body):
    raw = body.get("sequences") or [body.get("sequence")]
    if isinstance(raw, str):
        raw = [raw]
    seqs = [clean(s) for s in raw if str(s or "").strip()]
    if not seqs:
        raise ValueError("'sequence' is required.")
    if len(seqs) > MAX_SEQS:
        raise ValueError(f"At most {MAX_SEQS} sequences per request.")
    return seqs


def infer(body):
    import torch

    seqs = collect(body)
    model, tok = MODEL["model"], MODEL["tok"]
    out = []
    with torch.no_grad():
        for seq in seqs:
            ids = tok(seq, return_tensors="pt")["input_ids"]
            if DEVICE == "cuda":
                ids = ids.cuda()
            hidden = model(ids)[0][0]
            out.append({"length": len(seq), "mean": [round(float(x), 5) for x in hidden.float().mean(0).cpu()]})
    return {"model": NAME, "dim": len(out[0]["mean"]), "embeddings": out}


app = create_app("DNABERT-2", "/biology/magics/dnabert2/embeddings", load, infer)
