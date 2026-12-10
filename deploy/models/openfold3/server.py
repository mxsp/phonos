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


def _chain_ids(raw, fallback):
    if isinstance(raw, list):
        ids = [str(c).strip() for c in raw if str(c).strip()]
        return ids or [fallback]
    val = str(raw or "").strip()
    return [val] if val else [fallback]


def _polymer(kind, seq, chain_id):
    seq = "".join(str(seq or "").split()).upper()
    if not seq or not set(seq) <= _LETTERS[kind]:
        raise ValueError(f"Chain {chain_id}: '{kind}' sequence has invalid letters or is empty.")
    return {"molecule_type": kind, "chain_ids": _chain_ids(chain_id, "A"), "sequence": seq}


def _ligand(entry, chain_id):
    smiles = str(entry.get("smiles") or "").strip()
    ccd = entry.get("ccd_codes") or entry.get("ccd_code") or entry.get("ccd")
    if isinstance(ccd, str):
        ccd_list = [c.strip().upper() for c in re.split(r"[,;\s]+", ccd) if c.strip()]
    elif isinstance(ccd, list):
        ccd_list = [str(c).strip().upper() for c in ccd if str(c).strip()]
    else:
        ccd_list = []
    cids = _chain_ids(chain_id, "L")
    if smiles:
        if not _SMILES.match(smiles):
            raise ValueError(f"Chain {cids[0]}: not a valid SMILES string.")
        return {"molecule_type": "ligand", "chain_ids": cids, "smiles": smiles}
    if ccd_list:
        for code in ccd_list:
            if not _CCD.match(code):
                raise ValueError(f"Chain {cids[0]}: not a valid CCD code '{code}'.")
        return {"molecule_type": "ligand", "chain_ids": cids, "ccd_codes": ccd_list}
    raise ValueError(f"Chain {cids[0]}: a ligand needs 'smiles' or 'ccd_codes'.")


def _extract_msa_text(msa_obj):
    """Extract A3M/FASTA alignment text from NIM nested ``msa`` dict or bare string."""
    if not msa_obj:
        return ""
    if isinstance(msa_obj, str):
        return msa_obj.strip()
    if isinstance(msa_obj, dict):
        if isinstance(msa_obj.get("alignment"), str):
            return msa_obj["alignment"].strip()
        for sub in msa_obj.values():
            found = _extract_msa_text(sub)
            if found:
                return found
    return ""


def build_query(body, workdir=None):
    """Accept the NVIDIA OpenFold3 shape (``inputs[0].molecules``, sent by the Phonos worker)
    or the flat ``{"sequence", "ligand_smiles"}`` form used by the custom-model card.

    Follows the official ``aqlaboratory/openfold-3`` Pydantic ``query.json`` schema where
    ``chain_ids`` and ``ccd_codes`` are lists of strings.
    """
    use_msas = False
    inputs = body.get("inputs")
    if isinstance(inputs, list) and inputs:
        molecules = (inputs[0] or {}).get("molecules") or []
        if not molecules:
            raise ValueError("'inputs[0].molecules' is empty.")
        chains, total = [], 0
        for index, mol in enumerate(molecules):
            kind = str(mol.get("type") or mol.get("molecule_type") or "protein").lower()
            chain_id = mol.get("id") or mol.get("chain_ids") or chr(65 + index)
            if kind == "ligand":
                chains.append(_ligand(mol, chain_id))
            elif kind in _LETTERS:
                chain = _polymer(kind, mol.get("sequence"), chain_id)
                total += len(chain["sequence"])
                msa_text = _extract_msa_text(mol.get("msa"))
                if msa_text and workdir:
                    msa_path = os.path.join(workdir, f"msa_{index}.a3m")
                    with open(msa_path, "w", encoding="utf-8") as fh:
                        fh.write(msa_text + "\n")
                    chain["main_msa_file_paths"] = [msa_path]
                    use_msas = True
                chains.append(chain)
            else:
                raise ValueError(f"Chain {chain_id}: unknown molecule type '{kind}'.")
        if not total:
            raise ValueError("At least one protein, DNA or RNA chain is required.")
        if total > MAX_LEN:
            raise ValueError(f"Too many residues (max {MAX_LEN} in total).")
        query_entry = {"chains": chains}
        if use_msas:
            query_entry["use_msas"] = True
        return {"queries": {"query": query_entry}}

    raw_seq = str(body.get("sequence") or "").strip()
    seq_parts = [s.strip() for s in raw_seq.split(":") if s.strip()] if ":" in raw_seq else ([raw_seq] if raw_seq else [])
    if not seq_parts:
        raise ValueError("'sequence' must contain amino-acid letters only.")
    chains, total = [], 0
    next_idx = 0
    for part in seq_parts:
        seq = "".join(part.split()).upper()
        if not seq or not seq.isalpha():
            raise ValueError("'sequence' must contain amino-acid letters only.")
        total += len(seq)
        chains.append({"molecule_type": "protein", "chain_ids": [chr(65 + next_idx)], "sequence": seq})
        next_idx += 1
    if total > MAX_LEN:
        raise ValueError(f"Sequence too long (max {MAX_LEN} residues).")

    smiles = str(body.get("ligand_smiles") or "").strip()
    if smiles:
        if not _SMILES.match(smiles):
            raise ValueError("'ligand_smiles' is not a valid SMILES string.")
        chains.append({"molecule_type": "ligand", "chain_ids": [chr(65 + next_idx)], "smiles": smiles})
        next_idx += 1
    ccd_raw = str(body.get("ligand_ccd") or "").strip()
    if ccd_raw:
        codes = [c.strip().upper() for c in re.split(r"[,;\s]+", ccd_raw) if c.strip()]
        for code in codes:
            if not _CCD.match(code):
                raise ValueError(f"'ligand_ccd': not a valid CCD code '{code}'.")
        if codes:
            chains.append({"molecule_type": "ligand", "chain_ids": [chr(65 + next_idx)], "ccd_codes": codes})
    return {"queries": {"query": {"chains": chains}}}


def _diffusion_samples(body):
    raw = body.get("diffusion_samples")
    if raw in (None, ""):
        inputs = body.get("inputs")
        if isinstance(inputs, list) and inputs and isinstance(inputs[0], dict):
            raw = inputs[0].get("diffusion_samples")
    if raw in (None, ""):
        return 1
    try:
        return max(1, min(5, int(float(raw))))
    except (TypeError, ValueError):
        return 1


def _read_confidences(out_dir):
    scores = []
    for path in sorted(glob.glob(os.path.join(out_dir, "**", "*confidences*.json"), recursive=True)):
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                scores.append(data)
        except (OSError, ValueError):
            continue
    return scores


def load():
    if DEVICE != "cuda":
        raise RuntimeError("OpenFold3 needs an NVIDIA GPU (DEVICE=cuda).")
    if not os.environ.get("HF_TOKEN"):
        raise RuntimeError("HF_TOKEN is not set: add a Hugging Face token in Phonos and accept the OpenFold3 terms.")
    from huggingface_hub import hf_hub_download

    STATE["ckpt"] = hf_hub_download(REPO, CKPT, token=os.environ["HF_TOKEN"])


def infer(body):
    n_samples = _diffusion_samples(body)
    with tempfile.TemporaryDirectory() as work:
        query = build_query(body, workdir=work)
        qpath, out = os.path.join(work, "query.json"), os.path.join(work, "out")
        with open(qpath, "w", encoding="utf-8") as fh:
            json.dump(query, fh)
        cmd = ["run_openfold", "predict", "--query_json", qpath, "--inference_ckpt_path", STATE["ckpt"],
               "--output_dir", out, "--use_msa_server", "False"]
        if n_samples > 1:
            cmd += ["--num_diffusion_samples", str(n_samples)]
        run = subprocess.run(cmd, capture_output=True, text=True, timeout=7200, check=False)
        cifs = sorted(glob.glob(os.path.join(out, "**", "*_model.cif"), recursive=True))
        if run.returncode != 0 or not cifs:
            raise RuntimeError((run.stderr or run.stdout or "OpenFold3 produced no structure").strip()[-400:])
        scores = _read_confidences(out)
        structures = []
        for idx, path in enumerate(cifs):
            with open(path, encoding="utf-8") as fh:
                entry = {"structure": fh.read(), "format": "cif", "name": os.path.basename(path)}
            if idx < len(scores):
                entry["scores"] = scores[idx]
            structures.append(entry)
        resp = {"structures": structures}
        if scores:
            resp["scores"] = scores
        return resp


app = create_app("OpenFold3", "/biology/openfold/openfold3/predict", load, infer)
