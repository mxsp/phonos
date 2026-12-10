"""ProteinMPNN (dauparas/ProteinMPNN, MIT) behind the NVIDIA ProteinMPNN API shape."""
import glob
import os
import subprocess
import sys
import tempfile

from phonos_server import create_app

REPO = os.environ.get("PROTEINMPNN_DIR", "/opt/ProteinMPNN")


def load():
    if not os.path.isfile(os.path.join(REPO, "protein_mpnn_run.py")):
        raise RuntimeError(f"ProteinMPNN repository missing at {REPO}.")


def _flag(val, default=False):
    if val is None or val == "":
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        s = val.strip().lower()
        if s in ("1", "true", "yes", "on"):
            return True
        if s in ("0", "false", "no", "off"):
            return False
    return bool(val)


def infer(body):
    pdb = str(body.get("input_pdb") or "")
    if "ATOM" not in pdb:
        raise ValueError("'input_pdb' must contain PDB ATOM records.")
    n = max(1, min(int(float(body.get("num_seq_per_target") or 1)), 100))
    temps = body.get("sampling_temp") or [0.1]
    if not isinstance(temps, list):
        temps = [temps]
    # NVIDIA API name (sent by the Phonos worker) first, then the ProteinMPNN CLI name.
    chains = body.get("input_pdb_chains") or body.get("pdb_path_chains") or []
    if isinstance(chains, str):
        chains = chains.replace(",", " ").split()
    if not all(str(c).isalnum() for c in chains):
        raise ValueError("'input_pdb_chains' must be chain IDs.")
    if _flag(body.get("pssm_bias_flag"), False) or float(body.get("pssm_multi") or 0):
        raise ValueError("PSSM biasing is not supported by this self-hosted container.")
    with tempfile.TemporaryDirectory() as tmp:
        pdb_path = os.path.join(tmp, "input.pdb")
        with open(pdb_path, "w") as fh:
            fh.write(pdb)
        cmd = [sys.executable, os.path.join(REPO, "protein_mpnn_run.py"),
               "--pdb_path", pdb_path, "--out_folder", tmp,
               "--num_seq_per_target", str(n),
               "--sampling_temp", " ".join(str(float(t)) for t in temps),
               "--batch_size", "1", "--seed", str(int(float(body.get("seed") or 37)))]
        if _flag(body.get("ca_only"), False):
            cmd.append("--ca_only")
        if _flag(body.get("use_soluble_model"), False):
            cmd.append("--use_soluble_model")
        if chains:
            cmd += ["--pdb_path_chains", " ".join(str(c) for c in chains)]
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=1800, cwd=REPO)
        if out.returncode != 0:
            raise RuntimeError(out.stderr[-2000:] or "ProteinMPNN failed")
        fastas = glob.glob(os.path.join(tmp, "seqs", "*.fa"))
        if not fastas:
            raise RuntimeError("ProteinMPNN produced no sequences")
        with open(fastas[0]) as fh:
            mfasta = fh.read()
    scores = []
    for line in mfasta.splitlines():
        if line.startswith(">") and " score=" in line:
            try:
                scores.append(float(line.split(" score=")[1].split(",")[0]))
            except ValueError:
                pass
    return {"mfasta": mfasta, "scores": scores}


app = create_app("ProteinMPNN", "/biology/ipd/proteinmpnn/predict", load, infer)
