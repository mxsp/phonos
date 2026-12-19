"""RFdiffusion (RosettaCommons/RFdiffusion, BSD-3-Clause) de novo backbone design via its inference script.

POST /biology/ipd/rfdiffusion/generate
  {"contigs": "100-100", "num_designs": 1, "input_pdb": "<optional PDB text>",
   "hotspot_res": ["A50", "A51"], "diffusion_steps": 50, "noise_scale": 1.0, "partial_T": 10}
-> {"pdbs": ["<PDB text>", ...]}
"""
import glob
import os
import re
import shutil
import subprocess
import tempfile
import threading
import urllib.request

from phonos_server import DEVICE, create_app

REPO = "/opt/RFdiffusion"
MODELS = "/cache/models"
CKPT = "Base_ckpt.pt"
CKPT_URL = "http://files.ipd.uw.edu/pub/RFdiffusion/6f5902ac237024bdd0c176cb93063dc4/Base_ckpt.pt"
# RFdiffusion picks its checkpoint from the inputs (rfdiffusion/inference/model_runners.py): with
# ``ppi.hotspot_res`` set (binder design) it loads Complex_base_ckpt.pt, not Base_ckpt.pt. Only the base
# one is fetched at start-up; the binder checkpoint is downloaded when the first hotspot request needs it.
COMPLEX_CKPT = "Complex_base_ckpt.pt"
CKPT_URLS = {
    CKPT: CKPT_URL,
    COMPLEX_CKPT: "http://files.ipd.uw.edu/pub/RFdiffusion/e29311f6f1bf1af907f9ef9f44b8328b/Complex_base_ckpt.pt",
}
MIN_CKPT_BYTES = 10 * 1024 * 1024  # a real checkpoint is hundreds of MB; anything tiny is an error page
_CKPT_LOCK = threading.Lock()
MAX_DESIGNS = 8
_CONTIGS = re.compile(r"^[A-Za-z0-9\- /:]{1,200}$")
_HOTSPOT = re.compile(r"^[A-Za-z]\d+$")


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


def parse(body):
    contigs = str(body.get("contigs") or "100-100").strip()
    if not _CONTIGS.match(contigs):
        raise ValueError("'contigs' may only contain letters, digits, '-', '/', ':' and spaces (e.g. 100-100).")
    n = _int(body, "num_designs", 1, 1, MAX_DESIGNS)
    pdb = str(body.get("input_pdb") or "")
    if pdb and "ATOM" not in pdb:
        raise ValueError("'input_pdb' must be PDB text.")

    hotspots = body.get("hotspot_res") or []
    if isinstance(hotspots, str):
        hotspots = [h for h in re.split(r"[,;\s]+", hotspots) if h]
    hotspots = [str(h).strip().upper() for h in hotspots if str(h).strip()]
    for hs in hotspots:
        if not _HOTSPOT.match(hs):
            raise ValueError(f"Invalid hotspot '{hs}' (expected a chain letter then a number, e.g. A50).")

    diffusion_steps = _int(body, "diffusion_steps", 50, 1, 200)
    partial_t = body.get("partial_T")
    partial_t = _int(body, "partial_T", None, 1, diffusion_steps) if partial_t not in (None, "") else None

    noise_scale = body.get("noise_scale")
    if noise_scale in (None, ""):
        noise_scale = 1.0
    else:
        try:
            noise_scale = float(noise_scale)
        except (TypeError, ValueError):
            raise ValueError("'noise_scale' must be a number.") from None
        if not 0.0 <= noise_scale <= 2.0:
            raise ValueError("'noise_scale' must be between 0 and 2.")

    return {"contigs": contigs, "num_designs": n, "input_pdb": pdb, "hotspot_res": hotspots,
            "diffusion_steps": diffusion_steps, "noise_scale": noise_scale, "partial_T": partial_t}


def ensure_checkpoint(name):
    """Make sure ``name`` is in the cache volume (downloaded once, atomically). Returns its path."""
    target = os.path.join(MODELS, name)
    with _CKPT_LOCK:
        if os.path.isfile(target) and os.path.getsize(target) >= MIN_CKPT_BYTES:
            return target
        os.makedirs(MODELS, exist_ok=True)
        part = target + ".part"
        with urllib.request.urlopen(CKPT_URLS[name], timeout=120) as resp, open(part, "wb") as out:  # nosec B310 - fixed IPD URL
            shutil.copyfileobj(resp, out, 1024 * 1024)
        if os.path.getsize(part) < MIN_CKPT_BYTES:
            os.remove(part)
            raise RuntimeError(f"Downloading {name} failed: the server did not return a checkpoint.")
        os.replace(part, target)
    return target


def load():
    if DEVICE != "cuda":
        raise RuntimeError("RFdiffusion needs an NVIDIA GPU (DEVICE=cuda).")
    ensure_checkpoint(CKPT)


def infer(body):
    spec = parse(body)
    if spec["hotspot_res"]:
        ensure_checkpoint(COMPLEX_CKPT)
    with tempfile.TemporaryDirectory() as work:
        cmd = ["python", f"{REPO}/scripts/run_inference.py", f"inference.output_prefix={work}/design",
               f"inference.num_designs={spec['num_designs']}", f"contigmap.contigs=[{spec['contigs']}]",
               f"diffuser.T={spec['diffusion_steps']}", f"denoiser.noise_scale_ca={spec['noise_scale']}",
               f"denoiser.noise_scale_frame={spec['noise_scale']}",
               f"inference.model_directory_path={MODELS}", f"inference.schedule_directory_path={work}/schedules"]
        if spec["hotspot_res"]:
            cmd.append("ppi.hotspot_res=[" + ",".join(spec["hotspot_res"]) + "]")
        if spec["partial_T"] is not None:
            cmd.append(f"diffuser.partial_T={spec['partial_T']}")
        if spec["input_pdb"]:
            path = os.path.join(work, "input.pdb")
            with open(path, "w") as fh:
                fh.write(spec["input_pdb"])
            cmd.append(f"inference.input_pdb={path}")
        else:
            # Unconditional design: RFdiffusion falls back to examples/input_pdbs/1qys.pdb RELATIVE TO THE INSTALLED PACKAGE
            # (site-packages/examples), which pip does not install: FileNotFoundError on the first request (2026-12-18).
            # Use the checkout's copy.
            cmd.append(f"inference.input_pdb={REPO}/examples/input_pdbs/1qys.pdb")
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
