"""OpenFold3 (aqlaboratory/openfold-3, Apache-2.0) complex prediction through its ``run_openfold`` CLI.

The weights are gated on Hugging Face: the container needs ``HF_TOKEN`` for an account that accepted the
terms of OpenFold/OpenFold3. They download into the /cache volume on first start.

POST /biology/openfold/openfold3/predict  {"sequence": "MKT...", "ligand_smiles": "CCO" (optional)}
-> {"structures": [{"structure": "<mmCIF text>", "format": "cif"}]}
"""
import glob
import json
import os
import re
import subprocess
import tempfile

from phonos_server import DEVICE, create_app

REPO = "OpenFold/OpenFold3"
CKPT = os.environ.get("PHONOS_OPENFOLD3_CKPT", "checkpoints/of3-p2-155k.pt")
MAX_LEN = 1500
_SMILES = re.compile(r"^[A-Za-z0-9@+\-\[\]()=#$%/\\.:*~]{1,400}$")
STATE = {}


def build_query(body):
    seq = "".join(str(body.get("sequence") or "").split()).upper()
    if not seq or not seq.isalpha():
        raise ValueError("'sequence' must contain amino-acid letters only.")
    if len(seq) > MAX_LEN:
        raise ValueError(f"Sequence too long (max {MAX_LEN} residues).")
    chains = [{"molecule_type": "protein", "chain_ids": "A", "sequence": seq}]
    smiles = str(body.get("ligand_smiles") or "").strip()
    if smiles:
        if not _SMILES.match(smiles):
            raise ValueError("'ligand_smiles' is not a valid SMILES string.")
        chains.append({"molecule_type": "ligand", "chain_ids": "B", "smiles": smiles})
    return {"queries": {"query": {"chains": chains}}}


def load():
    if DEVICE != "cuda":
        raise RuntimeError("OpenFold3 needs an NVIDIA GPU (DEVICE=cuda).")
    if not os.environ.get("HF_TOKEN"):
        raise RuntimeError("HF_TOKEN is not set: add a Hugging Face token in Phonos and accept the OpenFold3 terms.")
    from huggingface_hub import hf_hub_download

    STATE["ckpt"] = hf_hub_download(REPO, CKPT, token=os.environ["HF_TOKEN"])


def infer(body):
    query = build_query(body)
    with tempfile.TemporaryDirectory() as work:
        qpath, out = os.path.join(work, "query.json"), os.path.join(work, "out")
        with open(qpath, "w") as fh:
            json.dump(query, fh)
        cmd = ["run_openfold", "predict", "--query_json", qpath, "--inference_ckpt_path", STATE["ckpt"],
               "--output_dir", out, "--use_msa_server", "False"]
        run = subprocess.run(cmd, capture_output=True, text=True, timeout=7200, check=False)
        cifs = sorted(glob.glob(os.path.join(out, "**", "*_model.cif"), recursive=True))
        if run.returncode != 0 or not cifs:
            raise RuntimeError((run.stderr or run.stdout or "OpenFold3 produced no structure").strip()[-400:])
        with open(cifs[0]) as fh:
            return {"structures": [{"structure": fh.read(), "format": "cif"}]}


app = create_app("OpenFold3", "/biology/openfold/openfold3/predict", load, infer)
