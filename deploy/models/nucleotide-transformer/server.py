"""Nucleotide Transformer v2 (InstaDeepAI, CC-BY-NC-SA-4.0: non-commercial) DNA embeddings.

POST /biology/instadeep/nucleotide-transformer/embeddings  {"sequence": "ACGT..."}  (or "sequences": [...])
-> {"model": ..., "dim": N, "embeddings": [{"length": L, "mean": [...]}]}
"""
import os

from phonos_server import DEVICE, create_app

NAME = os.environ.get("PHONOS_NT_MODEL", "nucleotide-transformer-v2-100m-multi-species")
MAX_LEN = 12000  # 6-mer tokens, 2048-token context
MAX_SEQS = 16
MODEL = {}


def load():
    import torch
    from transformers import AutoModelForMaskedLM, AutoTokenizer

    repo = f"InstaDeepAI/{NAME}"
    MODEL["tok"] = AutoTokenizer.from_pretrained(repo, trust_remote_code=True)
    model = AutoModelForMaskedLM.from_pretrained(repo, trust_remote_code=True).eval()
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
            enc = tok(seq, return_tensors="pt", truncation=True, max_length=2048)
            mask = enc["attention_mask"]
            if DEVICE == "cuda":
                enc = {k: v.cuda() for k, v in enc.items()}
                mask = mask.cuda()
            hidden = model(**enc, output_hidden_states=True).hidden_states[-1][0]
            keep = mask[0].bool()
            keep[0] = False  # CLS token
            out.append({"length": len(seq), "mean": [round(float(x), 5) for x in hidden[keep].float().mean(0).cpu()]})
    return {"model": NAME, "dim": len(out[0]["mean"]), "embeddings": out}


app = create_app("Nucleotide Transformer", "/biology/instadeep/nucleotide-transformer/embeddings", load, infer)
