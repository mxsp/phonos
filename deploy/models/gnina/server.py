"""GNINA (gnina/gnina, Apache-2.0 / GPL-2.0) docking with CNN scoring, run through its CLI.

POST /biology/gnina/dock  {"protein": "<PDB text>", "ligand": "<3D SDF text>", "num_poses": 5,
                           "center": [x, y, z] (optional), "size": 25 (optional)}
-> {"sdf": "<all poses, best first>", "ligand_positions": ["<SDF block>", ...], "scores": [{"affinity": ..., "cnn_score": ...}, ...]}
Without "center" the whole receptor is searched (blind docking).
"""
import os
import re
import subprocess
import tempfile

from phonos_server import create_app

MAX_POSES = 20


def parse(body):
    protein, ligand = str(body.get("protein") or ""), str(body.get("ligand") or "")
    if "ATOM" not in protein:
        raise ValueError("'protein' must be PDB text.")
    if "M  END" not in ligand:
        raise ValueError("'ligand' must be a 3D structure in SDF/MOL format (SMILES is not supported).")
    try:
        poses = int(float(body.get("num_poses") or 5))
    except (TypeError, ValueError):
        raise ValueError("'num_poses' must be a number.") from None
    if not 1 <= poses <= MAX_POSES:
        raise ValueError(f"'num_poses' must be between 1 and {MAX_POSES}.")
    box = None
    center_in = body.get("center")
    if isinstance(center_in, str):
        center_in = [v for v in center_in.replace(",", " ").split() if v]
    if center_in not in (None, "", []):
        try:
            center = [float(v) for v in center_in]
            size = float(body.get("size") or 25)
        except (TypeError, ValueError):
            raise ValueError("'center' must be three numbers and 'size' a number.") from None
        if len(center) != 3 or not 1 <= size <= 80:
            raise ValueError("'center' needs [x, y, z] and 'size' must be between 1 and 80 Å.")
        box = (center, size)
    return protein, ligand, poses, box


def split_poses(sdf):
    blocks = [b.strip("\n") + "\n$$$$\n" for b in sdf.split("$$$$") if b.strip()]
    scores = []
    for b in blocks:
        def field(name):
            m = re.search(rf">\s*<{name}>\s*\n\s*(-?[\d.]+)", b)
            return float(m.group(1)) if m else None

        entry = {"affinity": field("minimizedAffinity"), "cnn_score": field("CNNscore")}
        cnn_aff = field("CNNaffinity")
        if cnn_aff is not None:
            entry["cnn_affinity"] = cnn_aff
        scores.append(entry)
    return blocks, scores


def load():
    subprocess.run(["gnina", "--version"], capture_output=True, check=True, timeout=60)


VALID_CNN_SCORING = ("none", "rescore", "refinement", "all")


def infer(body):
    protein, ligand, poses, box = parse(body)
    exhaustiveness = None
    if body.get("exhaustiveness") not in (None, ""):
        try:
            exhaustiveness = max(1, min(64, int(float(body["exhaustiveness"]))))
        except (TypeError, ValueError):
            raise ValueError("'exhaustiveness' must be an integer between 1 and 64.") from None
    cnn_scoring = str(body.get("cnn_scoring") or "").strip().lower()
    if cnn_scoring and cnn_scoring not in VALID_CNN_SCORING:
        raise ValueError(f"'cnn_scoring' must be one of: {', '.join(VALID_CNN_SCORING)}.")
    with tempfile.TemporaryDirectory() as work:
        rec, lig, out = (os.path.join(work, n) for n in ("rec.pdb", "lig.sdf", "out.sdf"))
        for path, text in ((rec, protein), (lig, ligand)):
            with open(path, "w") as fh:
                fh.write(text)
        cmd = ["gnina", "-r", rec, "-l", lig, "-o", out, "--num_modes", str(poses), "--seed", "1"]
        if exhaustiveness is not None:
            cmd += ["--exhaustiveness", str(exhaustiveness)]
        if cnn_scoring:
            cmd += ["--cnn_scoring", cnn_scoring]
        if box:
            (x, y, z), size = box
            cmd += ["--center_x", str(x), "--center_y", str(y), "--center_z", str(z)]
            cmd += [f"--size_{a}={size}" for a in "xyz"]
        else:
            cmd += ["--autobox_ligand", rec, "--autobox_add", "4"]
        run = subprocess.run(cmd, capture_output=True, text=True, timeout=3600, check=False)
        if run.returncode != 0 or not os.path.isfile(out):
            raise RuntimeError((run.stderr or run.stdout or "gnina produced no poses").strip()[-400:])
        with open(out) as fh:
            blocks, scores = split_poses(fh.read())
        return {"sdf": "".join(blocks), "ligand_positions": blocks, "scores": scores}


app = create_app("GNINA", "/biology/gnina/dock", load, infer)
