"""Chai-1 (chaidiscovery/chai-lab, Apache-2.0) protein (+ ligand) complex prediction.

POST /biology/chaidiscovery/chai1/predict  {"sequence": "MKT...", "ligand_smiles": "CCO" (optional)}
-> {"structures": [{"structure": "<mmCIF text>", "format": "cif"}]}
"""
import glob
import os
import re
import tempfile
from pathlib import Path

from phonos_server import DEVICE, create_app

MAX_LEN = 1500
_SMILES = re.compile(r"^[A-Za-z0-9@+\-\[\]()=#$%/\\.:*~]{1,400}$")


def clean_sequence(seq):
    seq = "".join(str(seq or "").split()).upper()
    if not seq or not seq.isalpha():
        raise ValueError("'sequence' must contain amino-acid letters only.")
    if len(seq) > MAX_LEN:
        raise ValueError(f"Sequence too long (max {MAX_LEN} residues).")
    return seq


def build_fasta(body):
    text = f">protein|name=A\n{clean_sequence(body.get('sequence'))}\n"
    smiles = str(body.get("ligand_smiles") or "").strip()
    if smiles:
        if not _SMILES.match(smiles):
            raise ValueError("'ligand_smiles' is not a valid SMILES string.")
        text += f">ligand|name=L\n{smiles}\n"
    return text


def load():
    if DEVICE != "cuda":
        raise RuntimeError("Chai-1 needs an NVIDIA GPU (DEVICE=cuda).")
    from chai_lab.chai1 import run_inference  # noqa: F401  (import check)

    try:
        from chai_lab.utils.paths import download_inference_dependencies

        download_inference_dependencies()  # weights into the cache volume
    except ImportError:
        pass


def infer(body):
    import torch
    from chai_lab.chai1 import run_inference

    fasta = build_fasta(body)
    with tempfile.TemporaryDirectory() as work:
        path = Path(work) / "in.fasta"
        path.write_text(fasta)
        out = Path(work) / "out"
        run_inference(fasta_file=path, output_dir=out, num_trunk_recycles=3, num_diffn_timesteps=200,
                      seed=42, device=torch.device("cuda:0"), use_esm_embeddings=True)
        cifs = sorted(glob.glob(os.path.join(out, "pred.model_idx_*.cif")))
        if not cifs:
            raise RuntimeError("Chai-1 wrote no structure.")
        return {"structures": [{"structure": Path(c).read_text(), "format": "cif"} for c in cifs[:1]]}


app = create_app("Chai-1", "/biology/chaidiscovery/chai1/predict", load, infer)
