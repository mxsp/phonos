"""ESMFold (facebook/esmfold_v1, MIT) behind the NVIDIA ESMFold API shape."""
import os

from phonos_server import DEVICE, create_app

MODEL = {}


def load():
    import torch
    from transformers import EsmForProteinFolding

    model = EsmForProteinFolding.from_pretrained("facebook/esmfold_v1", low_cpu_mem_usage=True)
    if DEVICE == "cuda":
        model = model.cuda()
        model.esm = model.esm.half()
        model.trunk.set_chunk_size(64)
    else:
        torch.set_num_threads(max(1, os.cpu_count() or 1))
        model.trunk.set_chunk_size(32)
    model.eval()
    MODEL["model"] = model


def infer(body):
    import torch

    seq = "".join(str(body.get("sequence") or "").split()).upper()
    if not seq or not seq.isalpha():
        raise ValueError("'sequence' must be an amino-acid sequence.")
    if len(seq) > 1024:
        raise ValueError("Sequence too long (max 1024 residues).")
    with torch.no_grad():
        pdb = MODEL["model"].infer_pdb(seq)
    return {"pdbs": [pdb]}


app = create_app("ESMFold", "/biology/meta/esmfold", load, infer)
