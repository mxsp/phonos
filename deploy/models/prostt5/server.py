"""ProstT5 (Rostlab/ProstT5, MIT) translates between amino-acid sequences and Foldseek's 3Di structure alphabet.

POST /biology/rostlab/prostt5/translate
  {"mode": "aa2fold", "sequence": "MKT..."}              -> {"mode": "aa2fold", "three_di": "dvvlq...", "length": N}
  {"mode": "fold2aa", "sequence": "dvvlq...",            -> {"mode": "fold2aa", "sequences": ["MKT...", ...]}
   "num_sequences": 3}      (a 3Di string in, designed amino-acid sequences out: inverse folding)
  {"mode": "embedding", "sequence": "MKT..."}            -> {"model": ..., "dim": 1024, "embeddings": [{"length": N, "mean": [...]}]}

Generation settings are the ones from the ProstT5 README. Use the 3Di strings with Foldseek (``foldseek`` model).
"""
import os
import re

from phonos_server import DEVICE, create_app

NAME = os.environ.get("PHONOS_PROSTT5_MODEL", "Rostlab/ProstT5")
MAX_LEN = 1024
MAX_SEQS = 8
MODES = ("aa2fold", "fold2aa", "embedding")
THREE_DI = set("ACDEFGHIKLMNPQRSTVWY")  # the 20 states of the 3Di alphabet
MODEL = {}
GEN_AA2FOLD = {"do_sample": True, "num_beams": 3, "top_p": 0.95, "temperature": 1.2, "top_k": 6,
               "repetition_penalty": 1.2}
GEN_FOLD2AA = {"do_sample": True, "top_p": 0.85, "temperature": 1.0, "top_k": 3, "repetition_penalty": 1.2}


def load():
    import torch
    from transformers import AutoModelForSeq2SeqLM, T5Tokenizer

    MODEL["tok"] = T5Tokenizer.from_pretrained(NAME, do_lower_case=False, legacy=True)
    model = AutoModelForSeq2SeqLM.from_pretrained(NAME, low_cpu_mem_usage=True).eval()
    if DEVICE == "cuda":
        model = model.half().cuda()  # half precision is only supported on GPUs
    else:
        model = model.float()
        torch.set_num_threads(max(1, os.cpu_count() or 1))
    MODEL["model"] = model


def clean(seq, three_di=False):
    seq = "".join(str(seq or "").split())
    if not seq or not seq.isalpha():
        raise ValueError("'sequence' must contain letters only.")
    if len(seq) > MAX_LEN:
        raise ValueError(f"Sequence too long (max {MAX_LEN} residues).")
    seq = seq.upper()
    if three_di and set(seq) - THREE_DI:
        raise ValueError("A 3Di sequence uses only the letters " + "".join(sorted(THREE_DI)) + ".")
    return seq


def tokens(seq, mode):
    """Model input: residues separated by spaces behind the direction prefix (3Di states are lower case)."""
    if mode == "fold2aa":
        return "<fold2AA> " + " ".join(seq.lower())
    return "<AA2fold> " + " ".join(re.sub(r"[UZOB]", "X", seq))  # rare residues become X


def parse(body):
    mode = str(body.get("mode") or "aa2fold").strip().lower()
    if mode not in MODES:
        raise ValueError(f"'mode' must be one of {', '.join(MODES)}.")
    seq = clean(body.get("sequence"), three_di=(mode == "fold2aa"))
    try:
        count = int(float(body.get("num_sequences") or 1))
    except (TypeError, ValueError):
        raise ValueError("'num_sequences' must be a number.") from None
    if not 1 <= count <= MAX_SEQS:
        raise ValueError(f"'num_sequences' must be between 1 and {MAX_SEQS}.")
    return mode, seq, count


def _generate(model, tok, seq, mode, count):
    import torch

    enc = tok(tokens(seq, mode), add_special_tokens=True, return_tensors="pt")
    if DEVICE == "cuda":
        enc = {k: v.cuda() for k, v in enc.items()}
    kwargs = dict(GEN_FOLD2AA if mode == "fold2aa" else GEN_AA2FOLD)
    with torch.no_grad():
        out = model.generate(enc["input_ids"], attention_mask=enc["attention_mask"], max_length=len(seq),
                             min_length=len(seq), early_stopping=True, num_return_sequences=count, **kwargs)
    return ["".join(text.split(" ")) for text in tok.batch_decode(out, skip_special_tokens=True)]


def _embed(model, tok, seq):
    import torch

    enc = tok(tokens(seq, "aa2fold"), add_special_tokens=True, return_tensors="pt")
    if DEVICE == "cuda":
        enc = {k: v.cuda() for k, v in enc.items()}
    with torch.no_grad():
        hidden = model.encoder(enc["input_ids"], attention_mask=enc["attention_mask"]).last_hidden_state
    residues = hidden[0, 1:len(seq) + 1]  # drop the direction prefix and the closing </s>
    return {"length": len(seq), "mean": [round(float(x), 5) for x in residues.float().mean(0).cpu()]}


def infer(body):
    mode, seq, count = parse(body)
    model, tok = MODEL["model"], MODEL["tok"]
    if mode == "embedding":
        emb = _embed(model, tok, seq)
        return {"model": NAME, "dim": len(emb["mean"]), "embeddings": [emb]}
    out = _generate(model, tok, seq, mode, count if mode == "fold2aa" else 1)
    if mode == "aa2fold":
        return {"mode": mode, "three_di": out[0].lower(), "length": len(seq)}
    return {"mode": mode, "sequences": [s.upper() for s in out]}


app = create_app("ProstT5", "/biology/rostlab/prostt5/translate", load, infer)
