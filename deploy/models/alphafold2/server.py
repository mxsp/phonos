"""AlphaFold2 through ColabFold (sokrypton/ColabFold, MIT code; AlphaFold2 parameters CC-BY-4.0).

POST /biology/deepmind/alphafold2  {"sequence": "MKT..."}  (other fields of the NVIDIA request are ignored)
-> {"pdbs": ["<PDB text>"]}

Where the multiple sequence alignment comes from (the main quality lever):
* ``PHONOS_MSA_URL`` set: the Phonos ColabFold database container (``POST <url>/v1/msa``). Stays on your network.
* ``PHONOS_COLABFOLD_MSA_SERVER=1``: the public ColabFold server (api.colabfold.com). SENDS THE SEQUENCE OUT.
* neither: no MSA (single sequence). Works, but with clearly lower accuracy.
"""
import glob
import json
import os
import subprocess
import tempfile
import urllib.request

from phonos_server import DEVICE, create_app

MSA_URL = os.environ.get("PHONOS_MSA_URL", "").strip().rstrip("/")
PUBLIC_MSA = os.environ.get("PHONOS_COLABFOLD_MSA_SERVER", "0") == "1"
MODEL_TYPE = "alphafold2_ptm"
MAX_LEN = 1500


def _int_env(name, default, low, high):
    try:
        return max(low, min(high, int(float(os.environ.get(name, default)))))
    except ValueError:
        return default


RECYCLES = _int_env("PHONOS_AF2_RECYCLES", 3, 0, 12)
MODELS = _int_env("PHONOS_AF2_MODELS", 1, 1, 5)


def clean(seq):
    seq = "".join(str(seq or "").split()).upper()
    if not seq or not seq.isalpha():
        raise ValueError("'sequence' must contain amino-acid letters only.")
    if len(seq) > MAX_LEN:
        raise ValueError(f"Sequence too long (max {MAX_LEN} residues).")
    return seq


def plan(seq, work):
    """Write the ColabFold input and return ``(input_path, extra_args)`` for the MSA source in use."""
    if MSA_URL:
        req = urllib.request.Request(MSA_URL + "/v1/msa", json.dumps({"sequence": seq}).encode(),
                                     {"content-type": "application/json"})
        with urllib.request.urlopen(req, timeout=3600) as resp:  # nosec B310 - URL is set by the Phonos admin
            a3m = json.load(resp).get("a3m")
        if not a3m:
            raise RuntimeError("The MSA service returned no alignment.")
        path = os.path.join(work, "query.a3m")
        with open(path, "w") as fh:
            fh.write(a3m)
        return path, []
    path = os.path.join(work, "query.fasta")
    with open(path, "w") as fh:
        fh.write(f">query\n{seq}\n")
    return path, ["--msa-mode", "mmseqs2_uniref_env" if PUBLIC_MSA else "single_sequence"]


def load():
    from colabfold.download import default_data_dir, download_alphafold_params

    download_alphafold_params(MODEL_TYPE, default_data_dir)


def infer(body):
    seq = clean(body.get("sequence"))
    with tempfile.TemporaryDirectory() as work:
        path, extra = plan(seq, work)
        out = os.path.join(work, "out")
        cmd = ["colabfold_batch", path, out, "--model-type", MODEL_TYPE, "--num-models", str(MODELS),
               "--num-recycle", str(RECYCLES), "--num-relax", "0"] + extra
        run = subprocess.run(cmd, capture_output=True, text=True, timeout=7200, check=False)
        pdbs = sorted(glob.glob(os.path.join(out, "*_unrelaxed_rank_001*.pdb")))
        if run.returncode != 0 or not pdbs:
            raise RuntimeError((run.stderr or run.stdout or "ColabFold produced no structure").strip()[-400:])
        with open(pdbs[0]) as fh:
            return {"pdbs": [fh.read()]}


app = create_app("AlphaFold2 (ColabFold)", "/biology/deepmind/alphafold2", load, infer)
