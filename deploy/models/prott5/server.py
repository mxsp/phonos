"""ProtT5-XL (Rostlab/prot_t5_xl_uniref50, MIT) protein embeddings.

POST /biology/rostlab/prott5/embeddings  {"sequence": "MKT..."}  (or "sequences": [...])
-> {"model": ..., "dim": 1024, "embeddings": [{"length": L, "mean": [...]}]}
"""
import os
import re

from phonos_server import DEVICE, create_app

NAME = os.environ.get("PHONOS_PROTT5_MODEL", "Rostlab/prot_t5_xl_half_uniref50-enc")
MAX_LEN = 2000
MAX_SEQS = 16
MODEL = {}


def load():
    import torch
    from transformers import T5EncoderModel, T5Tokenizer

    MODEL["tok"] = T5Tokenizer.from_pretrained(NAME, do_lower_case=False, legacy=True)
    model = T5EncoderModel.from_pretrained(NAME).eval()
    if DEVICE == "cuda":
        model = model.half().cuda()
    else:
        model = model.float()
        torch.set_num_threads(max(1, os.cpu_count() or 1))
    MODEL["model"] = model


def clean(seq):
    seq = "".join(str(seq or "").split()).upper()
    if not seq or not seq.isalpha():
        raise ValueError("Sequences must contain amino-acid letters only.")
    if len(seq) > MAX_LEN:
        raise ValueError(f"Sequence too long (max {MAX_LEN} residues).")
    return seq


def to_tokens(seq):
    """ProtT5 expects space-separated residues, with rare amino acids mapped to X."""
    return " ".join(re.sub(r"[UZOB]", "X", seq))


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
            enc = tok(to_tokens(seq), return_tensors="pt")
            if DEVICE == "cuda":
                enc = {k: v.cuda() for k, v in enc.items()}
            hidden = model(**enc).last_hidden_state[0, : len(seq)]  # drop the closing </s>
            out.append({"length": len(seq), "mean": [round(float(x), 5) for x in hidden.float().mean(0).cpu()]})
    return {"model": NAME, "dim": len(out[0]["mean"]), "embeddings": out}


app = create_app("ProtT5", "/biology/rostlab/prott5/embeddings", load, infer)
