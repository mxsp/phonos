"""ChemBERTa-2 (DeepChem/ChemBERTa-77M-MTR, MIT) molecule embeddings from SMILES.

POST /biology/deepchem/chemberta/embeddings  {"smiles": "CCO"}  (or "smiles_list": [...])
-> {"model": ..., "dim": N, "embeddings": [{"smiles": ..., "mean": [...]}]}
"""
import os

from phonos_server import DEVICE, create_app

NAME = os.environ.get("PHONOS_CHEMBERTA_MODEL", "DeepChem/ChemBERTa-77M-MTR")
MAX_LEN = 512
MAX_MOLS = 64
MODEL = {}
_ALLOWED = set("ABCDEFGHIKLMNOPRSTUVWXYZabcdefghiklmnoprstuvy0123456789@+-[]()=#$%/\\.:*~")


def load():
    import torch
    from transformers import AutoModel, AutoTokenizer

    MODEL["tok"] = AutoTokenizer.from_pretrained(NAME)
    model = AutoModel.from_pretrained(NAME).eval()
    if DEVICE == "cuda":
        model = model.cuda()
    else:
        torch.set_num_threads(max(1, os.cpu_count() or 1))
    MODEL["model"] = model


def clean(smi):
    smi = str(smi or "").strip()
    if not smi or set(smi) - _ALLOWED:
        raise ValueError("Each entry must be a SMILES string.")
    if len(smi) > MAX_LEN:
        raise ValueError(f"SMILES too long (max {MAX_LEN} characters).")
    return smi


def collect(body):
    raw = body.get("smiles_list") or body.get("smiles") or body.get("sequence")
    if isinstance(raw, str):
        raw = [s for s in raw.replace(",", "\n").splitlines()]
    mols = [clean(s) for s in (raw or []) if str(s or "").strip()]
    if not mols:
        raise ValueError("'smiles' is required.")
    if len(mols) > MAX_MOLS:
        raise ValueError(f"At most {MAX_MOLS} molecules per request.")
    return mols


def infer(body):
    import torch

    mols = collect(body)
    model, tok = MODEL["model"], MODEL["tok"]
    out = []
    with torch.no_grad():
        for smi in mols:
            enc = tok(smi, return_tensors="pt", truncation=True, max_length=MAX_LEN)
            if DEVICE == "cuda":
                enc = {k: v.cuda() for k, v in enc.items()}
            hidden = model(**enc).last_hidden_state[0, 1:-1]
            if hidden.shape[0] == 0:
                raise ValueError(f"Could not tokenise {smi!r}.")
            out.append({"smiles": smi, "mean": [round(float(x), 5) for x in hidden.float().mean(0).cpu()]})
    return {"model": NAME, "dim": len(out[0]["mean"]), "embeddings": out}


app = create_app("ChemBERTa-2", "/biology/deepchem/chemberta/embeddings", load, infer)
