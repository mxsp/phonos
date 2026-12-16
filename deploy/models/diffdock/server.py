"""DiffDock-L (gcorso/DiffDock, MIT) behind the NVIDIA DiffDock API shape.

Built on the official ``rbgcsail/diffdock`` image. Upstream does not document the
in-container path or the pose file names, so both are discovered/parsed tolerantly.
"""
import glob
import os
import re
import subprocess
import sys
import tempfile

from phonos_server import create_app

POSE_RE = re.compile(r"^rank(\d+)_confidence(-?\d+(?:\.\d+)?)\.sdf$")
WARMUP_PDB = "".join(
    f"ATOM  {i * 3 + j + 1:5d}  {name:<3s} ALA A{i + 1:4d}    {i * 3.8 + j * 1.2:8.3f}{j * 0.8:8.3f}{0.0:8.3f}  1.00  0.00\n"
    for i in range(8) for j, name in enumerate(("N", "CA", "C"))
)
STATE = {}


def find_repo():
    candidates = [os.environ.get("DIFFDOCK_DIR", ""), "/home/appuser/DiffDock", "/app/DiffDock", "/DiffDock", "/opt/DiffDock"]
    candidates += [os.path.dirname(p) for p in glob.glob("/home/*/*/inference.py") + glob.glob("/*/*/inference.py")]
    for path in candidates:
        if path and os.path.isfile(os.path.join(path, "inference.py")):
            return path
    raise RuntimeError("Could not find DiffDock's inference.py in the image (set DIFFDOCK_DIR).")


def load():
    STATE["repo"] = find_repo()
    cache_dir = os.environ.get("DIFFDOCK_CACHE_DIR", "/cache")
    sentinel = os.path.join(cache_dir, ".diffdock_warmup_ok")
    if os.environ.get("PHONOS_SKIP_WARMUP_IF_CACHED") == "1" and (
        os.path.isfile(sentinel) or os.path.isfile(os.path.join(cache_dir, ".phonos_cached"))
    ):
        return
    # A tiny docking run downloads the checkpoints and language-model weights.
    dock(WARMUP_PDB, "CCO", None, 1, 5)
    try:
        os.makedirs(cache_dir, exist_ok=True)
        tmp = sentinel + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write("ok\n")
        os.replace(tmp, sentinel)
    except OSError:
        pass


def _config_with(poses, steps, workdir, no_final_step_noise=True):
    """DiffDock's config file overrides CLI flags, so write the values into a copy."""
    with open(os.path.join(STATE["repo"], "default_inference_args.yaml")) as fh:
        lines = fh.read().splitlines()
    text = "\n".join(lines)
    values = {"samples_per_complex": poses, "inference_steps": steps}
    if "actual_steps" in text:
        values["actual_steps"] = max(1, steps - 1)
    # Only set no_final_step_noise when this DiffDock build knows the flag; otherwise
    # honoring it silently would be a lie, so a non-default request is refused in dock().
    if "no_final_step_noise" in text:
        values["no_final_step_noise"] = bool(no_final_step_noise)
    out = [ln for ln in lines if ln.split(":")[0].strip() not in values]
    out += [f"{k}: {v}" for k, v in values.items()]
    path = os.path.join(workdir, "args.yaml")
    with open(path, "w") as fh:
        fh.write("\n".join(out) + "\n")
    return path


def parse_poses(out_dir):
    poses = []
    for path in glob.glob(os.path.join(out_dir, "**", "rank*_confidence*.sdf"), recursive=True):
        match = POSE_RE.match(os.path.basename(path))
        if match:
            with open(path) as fh:
                poses.append((int(match.group(1)), float(match.group(2)), fh.read()))
    poses.sort()
    return [p[2] for p in poses], [p[1] for p in poses]


def dock(protein, ligand, ligand_type, num_poses, steps, no_final_step_noise=True):
    with open(os.path.join(STATE["repo"], "default_inference_args.yaml")) as fh:
        if "no_final_step_noise" not in fh.read() and not no_final_step_noise:
            raise ValueError("This DiffDock build does not support 'no_final_step_noise'.")
    with tempfile.TemporaryDirectory() as tmp:
        protein_path = os.path.join(tmp, "protein.pdb")
        with open(protein_path, "w") as fh:
            fh.write(protein)
        is_file = ligand_type in ("sdf", "mol2") or (ligand_type is None and "M  END" in ligand)
        if is_file:
            ligand_arg = os.path.join(tmp, "ligand." + (ligand_type or "sdf"))
            with open(ligand_arg, "w") as fh:
                fh.write(ligand)
        else:
            ligand_arg = ligand.strip().splitlines()[0].split()[0]
            if ligand_arg.startswith("-"):
                raise ValueError("Invalid SMILES string.")
        out_dir = os.path.join(tmp, "out")
        cmd = [sys.executable, "-m", "inference", "--config", _config_with(num_poses, steps, tmp, no_final_step_noise),
               "--protein_path", protein_path, "--ligand", ligand_arg, "--out_dir", out_dir]
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=4 * 3600, cwd=STATE["repo"])
        if out.returncode != 0:
            raise RuntimeError((out.stderr or out.stdout)[-3000:] or "DiffDock failed")
        positions, confidence = parse_poses(out_dir)
    if not positions:
        raise RuntimeError("DiffDock produced no poses. See the container logs.")
    return positions, confidence


def infer(body):
    protein = str(body.get("protein") or "")
    ligand = str(body.get("ligand") or "")
    if "ATOM" not in protein:
        raise ValueError("'protein' must be PDB text (mmCIF is not supported by this container).")
    if not ligand.strip():
        raise ValueError("'ligand' is required (SMILES, SDF or MOL2 text).")
    ligand_type = str(body.get("ligand_file_type") or "").lower() or None
    if ligand_type == "txt":
        ligand_type = "smiles"
    num_poses = max(1, min(int(float(body.get("num_poses") or 5)), 20))
    steps = max(2, min(int(float(body.get("steps") or 20)), 100))
    # NVIDIA's API exposes time_divisions separately; DiffDock-L folds the denoising
    # schedule into inference_steps, so a time_divisions below the step count would be
    # ignored. Refuse that rather than pretend to honor it.
    time_divisions = body.get("time_divisions")
    if time_divisions not in (None, "") and int(float(time_divisions)) < steps:
        raise ValueError("'time_divisions' below 'steps' is not supported by this DiffDock build; set them equal.")
    raw_no_noise = body.get("no_final_step_noise", True)
    if isinstance(raw_no_noise, str):
        no_final_step_noise = raw_no_noise.strip().lower() not in ("0", "false", "no", "off")
    else:
        no_final_step_noise = bool(raw_no_noise)
    positions, confidence = dock(protein, ligand, ligand_type, num_poses, steps, no_final_step_noise)
    return {"ligand_positions": positions, "position_confidence": confidence, "protein": protein, "status": "success"}


app = create_app("DiffDock-L", "/biology/mit/diffdock", load, infer)
