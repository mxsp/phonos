"""P2Rank (rdk/p2rank, MIT) ligand-binding pocket prediction.

POST /biology/rdk/p2rank/predict  {"protein": "<PDB text>"}
-> {"pockets": [{"rank": 1, "score": 12.3, "probability": 0.8, "center": [x, y, z], "residues": ["A_12", ...]}]}
"""
import csv
import glob
import os
import subprocess
import tempfile

from phonos_server import create_app

P2RANK = os.environ.get("P2RANK_DIR", "/opt/p2rank")


def parse_predictions(text):
    """Rows of ``*_predictions.csv`` (header cells are space-padded) -> pocket dicts."""
    pockets = []
    for row in csv.DictReader(text.splitlines(), skipinitialspace=True):
        row = {str(k).strip(): (v or "").strip() for k, v in row.items() if k}
        try:
            pockets.append({
                "rank": int(row["rank"]), "score": float(row["score"]), "probability": float(row["probability"]),
                "center": [float(row["center_x"]), float(row["center_y"]), float(row["center_z"])],
                "residues": row.get("residue_ids", "").split(),
            })
        except (KeyError, ValueError):
            continue
    return pockets


def load():
    subprocess.run([f"{P2RANK}/prank", "help"], capture_output=True, timeout=120, check=False)


def infer(body):
    protein = str(body.get("protein") or "")
    if "ATOM" not in protein:
        raise ValueError("'protein' must be PDB text.")
    with tempfile.TemporaryDirectory() as work:
        pdb, out = os.path.join(work, "input.pdb"), os.path.join(work, "out")
        with open(pdb, "w") as fh:
            fh.write(protein)
        run = subprocess.run([f"{P2RANK}/prank", "predict", "-f", pdb, "-o", out], capture_output=True, text=True,
                             timeout=900, check=False)
        files = glob.glob(os.path.join(out, "*_predictions.csv"))
        if run.returncode != 0 or not files:
            raise RuntimeError((run.stderr or run.stdout or "P2Rank produced no predictions").strip()[-400:])
        with open(files[0]) as fh:
            return {"pockets": parse_predictions(fh.read())}


app = create_app("P2Rank", "/biology/rdk/p2rank/predict", load, infer)
