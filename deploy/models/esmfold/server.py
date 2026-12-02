"""ESMFold (facebook/esmfold_v1, MIT) behind the NVIDIA ESMFold API shape."""
import os

from phonos_server import DEVICE, create_app

MODEL = {}
CHUNK = int(os.environ.get("PHONOS_ESMFOLD_CHUNK", "64" if DEVICE == "cuda" else "32"))
MAX_LEN = int(os.environ.get("PHONOS_ESMFOLD_MAXLEN", "1024"))


def load():
    import torch
    from transformers import EsmForProteinFolding

    model = EsmForProteinFolding.from_pretrained("facebook/esmfold_v1", low_cpu_mem_usage=True)
    if DEVICE == "cuda":
        model = model.cuda()
        model.esm = model.esm.half()
        model.trunk.set_chunk_size(CHUNK)
    else:
        torch.set_num_threads(max(1, os.cpu_count() or 1))
        model.trunk.set_chunk_size(CHUNK)
    model.eval()
    MODEL["model"] = model


def infer(body):
    import torch

    seq = "".join(str(body.get("sequence") or "").split()).upper()
    if not seq or not seq.isalpha():
        raise ValueError("'sequence' must be an amino-acid sequence.")
    if len(seq) > MAX_LEN:
        raise ValueError(f"Sequence too long (max {MAX_LEN} residues).")
    with torch.no_grad():
        pdb = MODEL["model"].infer_pdb(seq)
    return {"pdbs": [pdb]}


app = create_app("ESMFold", "/biology/meta/esmfold", load, infer)
