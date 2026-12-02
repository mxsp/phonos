"""ESM-2 (facebook/esm2_*, MIT) protein embeddings.

POST /biology/meta/esm2/embeddings  {"sequence": "MKT..."}  (or "sequences": [...])
-> {"model": ..., "dim": N, "embeddings": [{"length": L, "mean": [...N floats]}]}
"""
import os

from phonos_server import DEVICE, create_app

NAME = os.environ.get("PHONOS_ESM2_MODEL", "esm2_t33_650M_UR50D")
MAX_LEN = 1022  # ESM-2 context minus BOS/EOS
MAX_SEQS = 16
MODEL = {}


def load():
    import torch
    from transformers import AutoModel, AutoTokenizer

    repo = f"facebook/{NAME}"
    MODEL["tok"] = AutoTokenizer.from_pretrained(repo)
    model = AutoModel.from_pretrained(repo).eval()
    if DEVICE == "cuda":
        model = model.half().cuda()
    else:
        torch.set_num_threads(max(1, os.cpu_count() or 1))
    MODEL["model"] = model


def _clean(seq):
    seq = "".join(str(seq or "").split()).upper()
    if not seq or not seq.isalpha():
        raise ValueError("Sequences must contain amino-acid letters only.")
    if len(seq) > MAX_LEN:
        raise ValueError(f"Sequence too long (max {MAX_LEN} residues).")
    return seq


def infer(body):
    import torch

    raw = body.get("sequences") or [body.get("sequence")]
    if isinstance(raw, str):
        raw = [raw]
    seqs = [_clean(s) for s in raw if str(s or "").strip()]
    if not seqs:
        raise ValueError("'sequence' is required.")
    if len(seqs) > MAX_SEQS:
        raise ValueError(f"At most {MAX_SEQS} sequences per request.")
    out = []
    model, tok = MODEL["model"], MODEL["tok"]
    with torch.no_grad():
        for seq in seqs:
            enc = tok(seq, return_tensors="pt")
            if DEVICE == "cuda":
                enc = {k: v.cuda() for k, v in enc.items()}
            hidden = model(**enc).last_hidden_state[0, 1:-1]  # drop BOS/EOS
            out.append({"length": len(seq), "mean": [round(float(x), 5) for x in hidden.float().mean(0).cpu()]})
    return {"model": NAME, "dim": len(out[0]["mean"]), "embeddings": out}


app = create_app("ESM-2", "/biology/meta/esm2/embeddings", load, infer)
