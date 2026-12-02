"""OmegaFold (HeliXonProtein/OmegaFold) single-sequence structure prediction, run through its CLI.

POST /biology/helixon/omegafold/predict  {"sequence": "MKT..."}  -> {"pdbs": ["<PDB text>"]}
"""
import glob
import os
import subprocess
import tempfile

from phonos_server import DEVICE, create_app

MAX_LEN = int(os.environ.get("PHONOS_OMEGAFOLD_MAXLEN", "1024"))
WARMUP = "MKTAYIAKQRQISFVKSHFSRQLEERLGLIEVQ"


def clean(seq):
    seq = "".join(str(seq or "").split()).upper()
    if not seq or not seq.isalpha():
        raise ValueError("'sequence' must contain amino-acid letters only.")
    if len(seq) > MAX_LEN:
        raise ValueError(f"Sequence too long (max {MAX_LEN} residues).")
    return seq


def fold(seq):
    with tempfile.TemporaryDirectory() as work:
        fasta, out = os.path.join(work, "in.fasta"), os.path.join(work, "out")
        os.makedirs(out)
        with open(fasta, "w") as fh:
            fh.write(f">query\n{seq}\n")
        cmd = ["python", "/opt/OmegaFold/main.py", fasta, out, "--device", "cuda" if DEVICE == "cuda" else "cpu"]
        run = subprocess.run(cmd, capture_output=True, text=True, timeout=3600, check=False)
        pdbs = sorted(glob.glob(os.path.join(out, "*.pdb")))
        if run.returncode != 0 or not pdbs:
            raise RuntimeError((run.stderr or run.stdout or "omegafold produced no structure").strip()[-400:])
        with open(pdbs[0]) as fh:
            return fh.read()


def load():
    fold(WARMUP)  # downloads the weights into the cache volume


def infer(body):
    return {"pdbs": [fold(clean(body.get("sequence")))]}


app = create_app("OmegaFold", "/biology/helixon/omegafold/predict", load, infer)
