"""LigandMPNN (dauparas/LigandMPNN, MIT code and weights): sequence design that sees ligands, metals and nucleic acids.

POST /biology/ipd/ligandmpnn/predict
  {"input_pdb": "<PDB text>", "num_seq_per_target": 4, "temperature": 0.1, "model_type": "ligand_mpnn",
   "chains_to_design": "A,B" (optional), "redesigned_residues": "A12 A13" (optional), "seed": 37 (optional)}
-> {"mfasta": "<FASTA: the input sequence first, then the designs>", "scores": [overall_confidence, ...], "model_type": ...}

``model_type`` is ``ligand_mpnn`` (default; uses HETATM ligands, metals and nucleotides in the file as context),
``protein_mpnn`` or ``soluble_mpnn``. Only the default-noise checkpoint of each is downloaded, on first start.
"""
import glob
import os
import re
import subprocess
import sys
import tempfile
import urllib.request

from phonos_server import create_app

REPO = os.environ.get("LIGANDMPNN_DIR", "/opt/LigandMPNN")
PARAMS = os.environ.get("LIGANDMPNN_PARAMS", "/cache/model_params")
BASE_URL = "https://files.ipd.uw.edu/pub/ligandmpnn/"
MIN_CKPT_BYTES = 1024 * 1024  # real checkpoints are several MB; anything smaller is an error page
# model_type -> (run.py flag for the checkpoint, file name of the default-noise checkpoint upstream uses)
CHECKPOINTS = {
    "ligand_mpnn": ("--checkpoint_ligand_mpnn", "ligandmpnn_v_32_010_25.pt"),
    "protein_mpnn": ("--checkpoint_protein_mpnn", "proteinmpnn_v_48_020.pt"),
    "soluble_mpnn": ("--checkpoint_soluble_mpnn", "solublempnn_v_48_020.pt"),
}
MAX_SEQS = 50
_RESIDUE = re.compile(r"^[A-Za-z0-9]\d+[A-Za-z]?$")  # chain id, residue number, optional insertion code
_CONFIDENCE = re.compile(r"overall_confidence=(-?\d+(?:\.\d+)?)")


def checkpoint_path(name):
    return os.path.join(PARAMS, name)


def ensure_checkpoint(name):
    """Download one checkpoint into the cache volume (atomically, so a half file is never used)."""
    target = checkpoint_path(name)
    if os.path.isfile(target) and os.path.getsize(target) >= MIN_CKPT_BYTES:
        return target
    os.makedirs(PARAMS, exist_ok=True)
    part = target + ".part"
    with urllib.request.urlopen(BASE_URL + name, timeout=120) as resp, open(part, "wb") as out:  # nosec B310 - fixed IPD URL
        while True:
            chunk = resp.read(1024 * 1024)
            if not chunk:
                break
            out.write(chunk)
    if os.path.getsize(part) < MIN_CKPT_BYTES:
        os.remove(part)
        raise RuntimeError(f"Downloading {name} failed: the server did not return a checkpoint.")
    os.replace(part, target)
    return target


def load():
    if not os.path.isfile(os.path.join(REPO, "run.py")):
        raise RuntimeError(f"LigandMPNN repository missing at {REPO}.")
    for _flag, name in CHECKPOINTS.values():
        ensure_checkpoint(name)


def _int(body, key, default, low, high):
    value = body.get(key)
    if value in (None, ""):
        return default
    try:
        value = int(float(value))
    except (TypeError, ValueError):
        raise ValueError(f"'{key}' must be a number.") from None
    if not low <= value <= high:
        raise ValueError(f"'{key}' must be between {low} and {high}.")
    return value


def _parse_residue_list(raw, field_name):
    items = raw or []
    if isinstance(items, str):
        items = items.replace(",", " ").split()
    items = [str(r).strip() for r in items if str(r).strip()]
    for r in items:
        if not _RESIDUE.match(r):
            raise ValueError(f"Invalid residue '{r}' in '{field_name}' (expected a chain ID and number, e.g. A12).")
    return items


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


def parse(body):
    """Validate a request; returns the values ``run.py`` is called with."""
    pdb = str(body.get("input_pdb") or "")
    if "ATOM" not in pdb:
        raise ValueError("'input_pdb' must contain PDB ATOM records.")
    model_type = str(body.get("model_type") or "ligand_mpnn").strip().lower()
    if model_type not in CHECKPOINTS:
        raise ValueError(f"'model_type' must be one of {', '.join(CHECKPOINTS)}.")
    count = _int(body, "num_seq_per_target", 4, 1, MAX_SEQS)

    temperature = body.get("temperature", body.get("sampling_temp"))
    if isinstance(temperature, list):  # the ProteinMPNN request shape allows a list; use its first entry
        temperature = temperature[0] if temperature else None
    if temperature in (None, ""):
        temperature = 0.1
    try:
        temperature = float(temperature)
    except (TypeError, ValueError):
        raise ValueError("'temperature' must be a number.") from None
    if not 0.01 <= temperature <= 2.0:
        raise ValueError("'temperature' must be between 0.01 and 2.")

    chains = body.get("chains_to_design") or body.get("pdb_path_chains") or []
    if isinstance(chains, str):
        chains = chains.replace(",", " ").split()
    chains = [str(c).strip() for c in chains if str(c).strip()]
    if not all(re.fullmatch(r"[A-Za-z0-9]", c) for c in chains):
        raise ValueError("'chains_to_design' must be chain IDs such as A B.")

    residues = _parse_residue_list(body.get("redesigned_residues"), "redesigned_residues")
    fixed_residues = _parse_residue_list(body.get("fixed_residues"), "fixed_residues")

    omit_aa = "".join(str(body.get("omit_AA") or body.get("omit_aa") or "").split()).upper()
    if omit_aa and not re.fullmatch(r"[ACDEFGHIKLMNPQRSTVWY]+", omit_aa):
        raise ValueError("'omit_AA' must contain standard one-letter amino acid codes (e.g. C or CM).")

    use_atom_context = _flag(body.get("ligand_mpnn_use_atom_context"), True)
    use_sc_context = _flag(body.get("ligand_mpnn_use_side_chain_context"), False)
    pack_sc = _flag(body.get("pack_side_chains"), False)

    seed = body.get("seed")
    seed = None if seed in (None, "") else _int(body, "seed", 0, 1, 2 ** 31 - 1)  # 0 would mean "random" upstream
    return {"pdb": pdb, "model_type": model_type, "count": count, "temperature": temperature,
            "chains": chains, "residues": residues, "fixed_residues": fixed_residues,
            "omit_aa": omit_aa, "use_atom_context": use_atom_context,
            "use_side_chain_context": use_sc_context, "pack_side_chains": pack_sc, "seed": seed}


def build_command(spec, pdb_path, out_dir):
    flag, name = CHECKPOINTS[spec["model_type"]]
    cmd = [sys.executable, "run.py", "--model_type", spec["model_type"], flag, checkpoint_path(name),
           "--pdb_path", pdb_path, "--out_folder", out_dir,
           "--number_of_batches", str(spec["count"]), "--batch_size", "1",
           "--temperature", str(spec["temperature"]), "--verbose", "0", "--save_stats", "0"]
    if spec["seed"] is not None:
        cmd += ["--seed", str(spec["seed"])]
    if spec["chains"]:
        cmd += ["--chains_to_design", ",".join(spec["chains"])]
    if spec["residues"]:
        cmd += ["--redesigned_residues", " ".join(spec["residues"])]
    if spec.get("fixed_residues"):
        cmd += ["--fixed_residues", " ".join(spec["fixed_residues"])]
    if spec.get("omit_aa"):
        cmd += ["--omit_AA", spec["omit_aa"]]
    if spec["model_type"] == "ligand_mpnn":
        if not spec.get("use_atom_context", True):
            cmd += ["--ligand_mpnn_use_atom_context", "0"]
        if spec.get("use_side_chain_context"):
            cmd += ["--ligand_mpnn_use_side_chain_context", "1"]
    if spec.get("pack_side_chains"):
        cmd += ["--pack_side_chains", "1", "--checkpoint_path_sc", checkpoint_path("ligandmpnn_sc_v_32_002_16.pt")]
    return cmd


def infer(body):
    spec = parse(body)
    ensure_checkpoint(CHECKPOINTS[spec["model_type"]][1])
    if spec.get("pack_side_chains"):
        ensure_checkpoint("ligandmpnn_sc_v_32_002_16.pt")
    packed_pdbs = []
    with tempfile.TemporaryDirectory() as tmp:
        pdb_path = os.path.join(tmp, "input.pdb")
        with open(pdb_path, "w") as fh:
            fh.write(spec["pdb"])
        out_dir = os.path.join(tmp, "out")
        run = subprocess.run(build_command(spec, pdb_path, out_dir), capture_output=True, text=True, timeout=1800,
                             cwd=REPO, check=False)
        fastas = sorted(glob.glob(os.path.join(out_dir, "seqs", "*.fa")))
        if run.returncode != 0 or not fastas:
            raise RuntimeError((run.stderr or run.stdout or "LigandMPNN produced no sequences").strip()[-2000:])
        with open(fastas[0]) as fh:
            mfasta = fh.read()
        if spec.get("pack_side_chains"):
            for ppath in sorted(glob.glob(os.path.join(out_dir, "packed", "*.pdb"))):
                with open(ppath, encoding="utf-8") as fh:
                    packed_pdbs.append(fh.read())
    scores = [float(m.group(1)) for line in mfasta.splitlines() if line.startswith(">")
              for m in [_CONFIDENCE.search(line)] if m]
    resp = {"mfasta": mfasta, "scores": scores, "model_type": spec["model_type"]}
    if packed_pdbs:
        resp["packed_pdbs"] = packed_pdbs
    return resp


app = create_app("LigandMPNN", "/biology/ipd/ligandmpnn/predict", load, infer)
