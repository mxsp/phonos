"""OmegaFold (HeliXonProtein/OmegaFold) single-sequence structure prediction, run through its CLI.

POST /biology/helixon/omegafold/predict  {"sequence": "MKT..."}  -> {"pdbs": ["<PDB text>"]}
"""
import glob
import logging
import os
import subprocess
import tempfile
import urllib.request

import phonos_server
from phonos_server import DEVICE, create_app

set_progress = getattr(phonos_server, "set_progress", lambda **_kw: None)

log = logging.getLogger("phonos-model")

MAX_LEN = int(os.environ.get("PHONOS_OMEGAFOLD_MAXLEN", "1024"))
WEIGHTS_URL = "https://helixon.s3.amazonaws.com/release1.pt"
WEIGHTS_PATH = os.path.join(os.path.expanduser("~"), ".cache", "omegafold_ckpt", "model.pt")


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
    """Download OmegaFold weights with live progress reporting (skipping slow CPU warmup fold)."""
    if os.path.isfile(WEIGHTS_PATH) and os.path.getsize(WEIGHTS_PATH) > 100_000_000:
        sz = os.path.getsize(WEIGHTS_PATH)
        set_progress(phase="Ready", downloaded_bytes=sz, total_bytes=sz, percent=100.0)
        log.info("OmegaFold weights already cached at %s (%.2f GB)", WEIGHTS_PATH, sz / 1e9)
        return
    os.makedirs(os.path.dirname(WEIGHTS_PATH), exist_ok=True)
    part = WEIGHTS_PATH + ".partial"
    set_progress(phase="Downloading weights", downloaded_bytes=0, total_bytes=0, detail=WEIGHTS_URL)
    log.info("Downloading OmegaFold weights from %s ...", WEIGHTS_URL)
    with urllib.request.urlopen(WEIGHTS_URL, timeout=60) as resp, open(part, "wb") as out:
        total = int(resp.headers.get("Content-Length") or 0)
        done = 0
        next_log_pct = 10
        while True:
            chunk = resp.read(1024 * 1024)
            if not chunk:
                break
            out.write(chunk)
            done += len(chunk)
            set_progress(phase="Downloading weights", downloaded_bytes=done, total_bytes=total)
            if total and done * 100 >= next_log_pct * total:
                log.info("OmegaFold weights: %.2f / %.2f GB (%d%%)", done / 1e9, total / 1e9, int(done * 100 / total))
                next_log_pct += 10
    os.replace(part, WEIGHTS_PATH)
    log.info("OmegaFold weights saved to %s", WEIGHTS_PATH)


def infer(body):
    return {"pdbs": [fold(clean(body.get("sequence")))]}


app = create_app("OmegaFold", "/biology/helixon/omegafold/predict", load, infer)
