"""OpenFold3 (aqlaboratory/openfold-3, Apache-2.0) complex prediction through its ``run_openfold`` CLI.

The weights are gated on Hugging Face: the container needs ``HF_TOKEN`` for an account that accepted the
terms of OpenFold/OpenFold3. They download into the /cache volume on first start.

POST /biology/openfold/openfold3/predict
  NVIDIA shape (sent by the Phonos worker): {"inputs": [{"molecules": [{"type": "protein", "id": "A",
  "sequence": "MKT..."}, {"type": "ligand", "id": "L", "smiles": "CCO"}]}]}
  or flat (custom-model card): {"sequence": "MKT...", "ligand_smiles": "CCO" (optional)}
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


_CCD = re.compile(r"^[A-Za-z0-9]{1,5}$")
_LETTERS = {"protein": set("ACDEFGHIKLMNPQRSTVWYXBZUO"), "dna": set("ACGTN"), "rna": set("ACGUN")}


def _polymer(kind, seq, chain_id):
    seq = "".join(str(seq or "").split()).upper()
    if not seq or not set(seq) <= _LETTERS[kind]:
        raise ValueError(f"Chain {chain_id}: '{kind}' sequence has invalid letters or is empty.")
    return {"molecule_type": kind, "chain_ids": chain_id, "sequence": seq}


def _ligand(entry, chain_id):
    smiles = str(entry.get("smiles") or "").strip()
    ccd = entry.get("ccd_codes") or entry.get("ccd_code") or entry.get("ccd")
    if isinstance(ccd, list):
        ccd = ccd[0] if ccd else ""
    ccd = str(ccd or "").strip().upper()
    if smiles:
        if not _SMILES.match(smiles):
            raise ValueError(f"Chain {chain_id}: not a valid SMILES string.")
        return {"molecule_type": "ligand", "chain_ids": chain_id, "smiles": smiles}
    if ccd:
        if not _CCD.match(ccd):
            raise ValueError(f"Chain {chain_id}: not a valid CCD code.")
        return {"molecule_type": "ligand", "chain_ids": chain_id, "ccd_codes": ccd}
    raise ValueError(f"Chain {chain_id}: a ligand needs 'smiles' or 'ccd_codes'.")


def build_query(body):
    """Accept the NVIDIA OpenFold3 shape (``inputs[0].molecules``, sent by the Phonos worker)
    or the flat ``{"sequence", "ligand_smiles"}`` form used by the custom-model card."""
    inputs = body.get("inputs")
    if isinstance(inputs, list) and inputs:
        molecules = (inputs[0] or {}).get("molecules") or []
        if not molecules:
            raise ValueError("'inputs[0].molecules' is empty.")
        chains, total = [], 0
        for index, mol in enumerate(molecules):
            kind = str(mol.get("type") or mol.get("molecule_type") or "protein").lower()
            chain_id = str(mol.get("id") or chr(65 + index))
            if kind == "ligand":
                chains.append(_ligand(mol, chain_id))
            elif kind in _LETTERS:
                chain = _polymer(kind, mol.get("sequence"), chain_id)
                total += len(chain["sequence"])
                chains.append(chain)
            else:
                raise ValueError(f"Chain {chain_id}: unknown molecule type '{kind}'.")
        if not total:
            raise ValueError("At least one protein, DNA or RNA chain is required.")
        if total > MAX_LEN:
            raise ValueError(f"Too many residues (max {MAX_LEN} in total).")
        return {"queries": {"query": {"chains": chains}}}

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
        structures = []
        for path in cifs:
            with open(path) as fh:
                structures.append({"structure": fh.read(), "format": "cif"})
        return {"structures": structures}


app = create_app("OpenFold3", "/biology/openfold/openfold3/predict", load, infer)
