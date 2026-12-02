"""RFdiffusion (RosettaCommons/RFdiffusion, BSD-3-Clause) de novo backbone design via its inference script.

POST /biology/ipd/rfdiffusion/generate  {"contigs": "100-100", "num_designs": 1, "input_pdb": "<optional PDB text>"}
-> {"pdbs": ["<PDB text>", ...]}
"""
import glob
import os
import re
import subprocess
import tempfile
import urllib.request

from phonos_server import DEVICE, create_app

REPO = "/opt/RFdiffusion"
MODELS = "/cache/models"
CKPT = "Base_ckpt.pt"
CKPT_URL = "http://files.ipd.uw.edu/pub/RFdiffusion/6f5902ac237024bdd0c176cb93063dc4/Base_ckpt.pt"
MAX_DESIGNS = 4
_CONTIGS = re.compile(r"^[A-Za-z0-9\- /:]{1,200}$")


def parse(body):
    contigs = str(body.get("contigs") or "100-100").strip()
    if not _CONTIGS.match(contigs):
        raise ValueError("'contigs' may only contain letters, digits, '-', '/', ':' and spaces (e.g. 100-100).")
    try:
        n = int(float(body.get("num_designs") or 1))
    except (TypeError, ValueError):
        raise ValueError("'num_designs' must be a number.") from None
    if not 1 <= n <= MAX_DESIGNS:
        raise ValueError(f"'num_designs' must be between 1 and {MAX_DESIGNS}.")
    pdb = str(body.get("input_pdb") or "")
    if pdb and "ATOM" not in pdb:
        raise ValueError("'input_pdb' must be PDB text.")
    return contigs, n, pdb


def load():
    if DEVICE != "cuda":
        raise RuntimeError("RFdiffusion needs an NVIDIA GPU (DEVICE=cuda).")
    os.makedirs(MODELS, exist_ok=True)
    target = os.path.join(MODELS, CKPT)
    if not os.path.isfile(target):
        urllib.request.urlretrieve(CKPT_URL, target + ".part")
        os.replace(target + ".part", target)


def infer(body):
    contigs, n, pdb = parse(body)
    with tempfile.TemporaryDirectory() as work:
        cmd = ["python", f"{REPO}/scripts/run_inference.py", f"inference.output_prefix={work}/design",
               f"inference.num_designs={n}", f"contigmap.contigs=[{contigs}]",
               f"inference.model_directory_path={MODELS}", f"inference.schedule_directory_path={work}/schedules"]
        if pdb:
            path = os.path.join(work, "input.pdb")
            with open(path, "w") as fh:
                fh.write(pdb)
            cmd.append(f"inference.input_pdb={path}")
        run = subprocess.run(cmd, capture_output=True, text=True, timeout=3600, check=False, cwd=REPO)
        files = sorted(glob.glob(os.path.join(work, "design_*.pdb")))
        if run.returncode != 0 or not files:
            raise RuntimeError((run.stderr or run.stdout or "RFdiffusion produced no design").strip()[-400:])
        out = []
        for f in files:
            with open(f) as fh:
                out.append(fh.read())
        return {"pdbs": out}


app = create_app("RFdiffusion", "/biology/ipd/rfdiffusion/generate", load, infer)
