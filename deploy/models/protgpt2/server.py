"""ProtGPT2 (nferruz/ProtGPT2; card says Apache-2.0, repository LICENSE says MIT): an unconditional protein language model
that writes new protein sequences.

POST /biology/nferruz/protgpt2/generate
  {"num_sequences": 5, "max_tokens": 100, "top_k": 950, "repetition_penalty": 1.2, "temperature": 1.0, "seed": 1}
-> {"sequences": ["MGEAA...", ...], "mfasta": ">protgpt2_1\\nMGEAA...\\n...", "model": "nferruz/ProtGPT2"}

``max_tokens`` counts BPE tokens (about four residues each), not residues. The defaults are the Hugging Face model card's.
"""
import os

from phonos_server import DEVICE, create_app

NAME = os.environ.get("PHONOS_PROTGPT2_MODEL", "nferruz/ProtGPT2")
PROMPT = "<|endoftext|>"
EOS_ID = 0  # <|endoftext|>, as in the model card
MAX_SEQS = 10
MODEL = {}


def load():
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer

    MODEL["tok"] = AutoTokenizer.from_pretrained(NAME)
    model = AutoModelForCausalLM.from_pretrained(NAME).eval()
    if DEVICE == "cuda":
        model = model.half().cuda()
    else:
        torch.set_num_threads(max(1, os.cpu_count() or 1))
    MODEL["model"] = model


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


def parse(body):
    seed = body.get("seed")
    return {
        "count": _number(body, "num_sequences", 1, 1, MAX_SEQS, int),
        "max_tokens": _number(body, "max_tokens", 100, 10, 512, int),
        "top_k": _number(body, "top_k", 950, 1, 5000, int),
        "repetition_penalty": _number(body, "repetition_penalty", 1.2, 1.0, 2.0),
        "temperature": _number(body, "temperature", 1.0, 0.1, 2.0),
        "seed": None if seed in (None, "") else _number(body, "seed", 0, 0, 2 ** 31 - 1, int),
    }


def residues(text):
    """Amino acids of one generated text: ProtGPT2 writes FASTA lines of 60 and the end-of-text marker."""
    text = text.replace(PROMPT, "")
    return "".join(ch for ch in text.upper() if ch.isalpha())


def collect(texts):
    """The response for the decoded generations: clean sequences plus a multi-FASTA of them."""
    sequences = [s for s in (residues(t) for t in texts) if s]
    if not sequences:
        raise RuntimeError("ProtGPT2 generated no sequence; try again or raise max_tokens.")
    mfasta = "".join(f">protgpt2_{i}\n{s}\n" for i, s in enumerate(sequences, 1))
    return {"sequences": sequences, "mfasta": mfasta, "model": NAME}


def infer(body):
    import torch

    spec = parse(body)
    model, tok = MODEL["model"], MODEL["tok"]
    if spec["seed"] is not None:
        torch.manual_seed(spec["seed"])
    enc = tok(PROMPT, return_tensors="pt")
    if DEVICE == "cuda":
        enc = {k: v.cuda() for k, v in enc.items()}
    with torch.no_grad():
        out = model.generate(enc["input_ids"], attention_mask=enc["attention_mask"], max_length=spec["max_tokens"],
                             do_sample=True, top_k=spec["top_k"], temperature=spec["temperature"],
                             repetition_penalty=spec["repetition_penalty"], num_return_sequences=spec["count"],
                             eos_token_id=EOS_ID, pad_token_id=EOS_ID)
    return collect(tok.batch_decode(out, skip_special_tokens=False))


app = create_app("ProtGPT2", "/biology/nferruz/protgpt2/generate", load, infer)
