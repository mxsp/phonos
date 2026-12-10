"""AlphaFold 3 (google-deepmind/alphafold3) behind a small Phonos JSON API.

Weights are never baked into the image. Two supported setups after obtaining
authorization from Google DeepMind (https://forms.gle/svvpY4u2jsHEwWYS6):

1. **Containers (bind mount):** Mount the folder holding ``af3.bin(.zst)`` read-only
   at ``PHONOS_AF3_MODELS`` (default ``/root/models``) with ``PHONOS_AF3_WEIGHTS_SOURCE=mounted_only``
   (the default when unset).
2. **Model Library (Download & deploy):** After accepting Google DeepMind's non-commercial
   AlphaFold 3 terms, set ``PHONOS_AF3_WEIGHTS_SOURCE`` to ``gcs_official``, ``custom_url``,
   or ``huggingface`` so the container downloads your authorized parameter file into
   ``PHONOS_AF3_CACHE_MODELS`` (default ``/cache/models``) on first start.

Request (``POST /biology/deepmind/alphafold3/predict``)::

    {"name": "job", "sequences": [{"protein": {"id": "A", "sequence": "MKT..."}},
                                  {"ligand": {"id": "B", "smiles": "CCO"}}],
     "model_seeds": [1], "run_data_pipeline": true}

or, for convenience, ``{"sequence": "MKT...", "ligand_smiles": "CCO", "ligand_ccd": "ATP"}``.
Response: ``{"structures": [{"format": "mmcif", "structure": "..."}], "confidences": {...}}``.
"""
from __future__ import annotations

import glob
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.parse
import urllib.request
from typing import Optional

from phonos_server import create_app

try:
    from phonos_server import set_progress
except ImportError:  # unit-test stubs that only expose create_app
    def set_progress(**_kw):
        pass

AF3_DIR = os.environ.get("PHONOS_AF3_DIR", "/app/alphafold")
MODELS = os.environ.get("PHONOS_AF3_MODELS", "/root/models")
CACHE_MODELS = os.environ.get("PHONOS_AF3_CACHE_MODELS", "/cache/models")
DB_DIR = os.environ.get("PHONOS_AF3_DB", "/root/public_databases")
TIMEOUT_S = int(os.environ.get("PHONOS_AF3_TIMEOUT", "14400"))
API_PATH = "/biology/deepmind/alphafold3/predict"

GCS_OFFICIAL_BASE = "https://storage.googleapis.com/alphafold3"
ALLOWED_WEIGHT_FILES = ("af3.bin", "af3.bin.zst", "af3_synthid.bin.zst", "af3_leaving_atom.bin.zst")

_AA = re.compile(r"^[ACDEFGHIKLMNPQRSTVWYXBZUO]+$")
_NA = re.compile(r"^[ACGTUN]+$")
_ID = re.compile(r"^[A-Z]{1,4}$")
_SMILES = re.compile(r"^[A-Za-z0-9@+\-\[\]\(\)=#$%/\\.:*]{1,500}$")
_HF_REPO_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")


def _dir_has_weights(path: str) -> bool:
    if not path or not os.path.isdir(path):
        return False
    return any(os.path.isfile(os.path.join(path, f)) for f in ALLOWED_WEIGHT_FILES)


def active_model_dir() -> Optional[str]:
    """Return the model weights directory holding parameters (mounted /root/models first, then /cache/models)."""
    if _dir_has_weights(MODELS):
        return MODELS
    if _dir_has_weights(CACHE_MODELS):
        return CACHE_MODELS
    return None


def weights_present() -> bool:
    return active_model_dir() is not None


def databases_present() -> bool:
    return os.path.isdir(DB_DIR) and any(os.scandir(DB_DIR))


def _download_file(url: str, dest_path: str) -> None:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("AlphaFold 3 weights URL must be a valid http(s) URL.")
    os.makedirs(os.path.dirname(dest_path), exist_ok=True)
    part_path = dest_path + ".part"
    req = urllib.request.Request(url, headers={"User-Agent": "phonos-alphafold3-loader/1.0"})
    downloaded = 0
    try:
        with urllib.request.urlopen(req, timeout=1800) as resp:  # nosec B310
            total = int(resp.headers.get("Content-Length") or 0)
            with open(part_path, "wb") as out:
                while True:
                    chunk = resp.read(1024 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
                    downloaded += len(chunk)
                    pct = round(min(99.0, downloaded * 100.0 / total), 1) if total > 0 else None
                    set_progress(
                        phase="Downloading AlphaFold 3 parameters…",
                        downloaded_bytes=downloaded,
                        total_bytes=total or None,
                        percent=pct,
                        downloading=True,
                    )
        if downloaded <= 0:
            raise RuntimeError(f"Downloaded empty weights file from {url}.")
        os.replace(part_path, dest_path)
    except Exception:
        try:
            if os.path.exists(part_path):
                os.remove(part_path)
        except OSError:
            pass
        raise


def ensure_weights() -> str:
    """Return the active weights folder, downloading into CACHE_MODELS if configured."""
    existing = active_model_dir()
    if existing:
        set_progress(phase="AlphaFold 3 weights ready", percent=100, downloading=False)
        return existing

    source = (os.environ.get("PHONOS_AF3_WEIGHTS_SOURCE") or "mounted_only").strip().lower()
    variant = (os.environ.get("PHONOS_AF3_WEIGHTS_FILE") or "af3.bin.zst").strip()
    if variant not in ALLOWED_WEIGHT_FILES:
        variant = "af3.bin.zst"

    if source == "mounted_only":
        raise RuntimeError(
            f"AlphaFold 3 weights not found in {MODELS} or {CACHE_MODELS}. Request authorization from Google DeepMind "
            "(https://forms.gle/svvpY4u2jsHEwWYS6 — see 'Obtaining Model Parameters' in github.com/google-deepmind/alphafold3). "
            "In mounted_only mode Phonos never downloads them automatically — mount the folder with af3.bin.zst at /root/models "
            "(Containers) or deploy via Model Library with an authorized weights source (gcs_official, custom_url, or huggingface)."
        )

    os.makedirs(CACHE_MODELS, exist_ok=True)

    if source == "gcs_official":
        url = f"{GCS_OFFICIAL_BASE}/{variant}"
        dest = os.path.join(CACHE_MODELS, variant)
        set_progress(phase=f"Downloading {variant} from Google DeepMind GCS…", percent=5, downloading=True)
        _download_file(url, dest)
        set_progress(phase="AlphaFold 3 weights ready", percent=100, downloading=False)
        return CACHE_MODELS

    if source == "custom_url":
        custom_url = (os.environ.get("PHONOS_AF3_WEIGHTS_URL") or "").strip()
        if not custom_url:
            raise RuntimeError("PHONOS_AF3_WEIGHTS_URL is required when PHONOS_AF3_WEIGHTS_SOURCE=custom_url.")
        path_name = os.path.basename(urllib.parse.urlparse(custom_url).path or "")
        fname = path_name if path_name in ALLOWED_WEIGHT_FILES else ("af3.bin" if path_name.endswith(".bin") else variant)
        dest = os.path.join(CACHE_MODELS, fname)
        set_progress(phase=f"Downloading AlphaFold 3 weights ({fname})…", percent=5, downloading=True)
        _download_file(custom_url, dest)
        set_progress(phase="AlphaFold 3 weights ready", percent=100, downloading=False)
        return CACHE_MODELS

    if source == "huggingface":
        repo_id = (os.environ.get("PHONOS_AF3_HF_REPO") or "").strip()
        if not repo_id or not _HF_REPO_RE.match(repo_id):
            raise RuntimeError("Valid PHONOS_AF3_HF_REPO (org/repo) is required when PHONOS_AF3_WEIGHTS_SOURCE=huggingface.")
        from huggingface_hub import hf_hub_download  # type: ignore

        token = (os.environ.get("HF_TOKEN") or "").strip() or None
        set_progress(phase=f"Downloading AlphaFold 3 weights from Hugging Face ({repo_id})…", percent=10, downloading=True)
        candidates = [variant] + [f for f in ("af3.bin.zst", "af3.bin") if f != variant]
        last_err: Optional[Exception] = None
        for cand in candidates:
            try:
                hf_hub_download(repo_id=repo_id, filename=cand, local_dir=CACHE_MODELS, token=token)
                set_progress(phase="AlphaFold 3 weights ready", percent=100, downloading=False)
                return CACHE_MODELS
            except Exception as exc:  # noqa: BLE001
                last_err = exc
        raise RuntimeError(f"Could not download AlphaFold 3 weights from Hugging Face repo {repo_id}: {last_err}")

    raise RuntimeError(
        f"Unsupported PHONOS_AF3_WEIGHTS_SOURCE={source!r}. Choose mounted_only, gcs_official, custom_url, or huggingface."
    )


def load():
    ensure_weights()


def _coerce_bool(val, default):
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


def _normalize_chain_id(raw_id, index):
    """Accept either a single chain ID string or an official AF3 homomer list of IDs."""
    if isinstance(raw_id, list):
        if not raw_id:
            raise ValueError(f"sequences[{index}]: chain id list must not be empty.")
        ids = []
        for item in raw_id:
            cid = str(item or "").upper()
            if not _ID.match(cid):
                raise ValueError(f"sequences[{index}]: chain id must be 1-4 capital letters.")
            ids.append(cid)
        return ids
    cid = str(raw_id or "").upper()
    if not _ID.match(cid):
        raise ValueError(f"sequences[{index}]: chain id must be 1-4 capital letters.")
    return cid


def _chain(entry, index):
    if not isinstance(entry, dict) or len(entry) != 1:
        raise ValueError(f"sequences[{index}] must have exactly one of protein, rna, dna, ligand.")
    kind, body = next(iter(entry.items()))
    if kind not in ("protein", "rna", "dna", "ligand") or not isinstance(body, dict):
        raise ValueError(f"sequences[{index}]: unknown entity type {kind!r}.")
    cid = _normalize_chain_id(body.get("id"), index)
    if kind == "ligand":
        smiles, ccd = body.get("smiles"), body.get("ccdCodes")
        if smiles and _SMILES.match(str(smiles)):
            return {"ligand": {"id": cid, "smiles": str(smiles)}}
        if isinstance(ccd, list) and ccd and all(isinstance(c, str) and c.isalnum() and len(c) <= 5 for c in ccd):
            return {"ligand": {"id": cid, "ccdCodes": [c.upper() for c in ccd]}}
        raise ValueError(f"sequences[{index}]: ligand needs a valid 'smiles' or 'ccdCodes'.")
    seq = "".join(str(body.get("sequence") or "").split()).upper()
    if not seq or not (_AA if kind == "protein" else _NA).match(seq):
        raise ValueError(f"sequences[{index}]: invalid {kind} sequence.")
    out = {"id": cid, "sequence": seq}
    # Pass through official AF3 entity fields (PTM modifications, pre-computed MSAs & templates).
    for key in ("modifications", "unpairedMsa", "pairedMsa", "unpairedMsaPath", "pairedMsaPath", "templates"):
        if key in body:
            out[key] = body[key]
    return {kind: out}


def build_input(body):
    """Validate the request and return (fold_input dict, run_data_pipeline bool)."""
    if not isinstance(body, dict):
        raise ValueError("Request body must be a JSON object.")
    seqs = body.get("sequences")
    if not seqs and body.get("sequence"):
        raw_seq = str(body["sequence"]).strip()
        parts = [p.strip() for p in raw_seq.split(":") if p.strip()] if ":" in raw_seq else [raw_seq]
        seqs = []
        next_cid = ord("A")
        for part in parts:
            seqs.append({"protein": {"id": chr(next_cid), "sequence": part}})
            next_cid += 1
        extra = str(body.get("additional_chains") or "").strip()
        if extra:
            for line in extra.splitlines():
                ln = line.strip()
                if not ln or ln.startswith("#"):
                    continue
                if ":" in ln:
                    k_raw, s_raw = ln.split(":", 1)
                    k = k_raw.strip().lower()
                else:
                    k, s_raw = "protein", ln
                if k not in ("protein", "dna", "rna"):
                    raise ValueError(f"Unsupported entity '{k}' in additional_chains (use protein, dna, or rna).")
                seqs.append({k: {"id": chr(next_cid), "sequence": s_raw.strip()}})
                next_cid += 1
        if body.get("ligand_smiles"):
            seqs.append({"ligand": {"id": chr(next_cid), "smiles": body["ligand_smiles"]}})
            next_cid += 1
        if body.get("ligand_ccd"):
            codes = [c.strip().upper() for c in str(body["ligand_ccd"]).split(",") if c.strip()]
            if codes:
                seqs.append({"ligand": {"id": chr(next_cid), "ccdCodes": codes}})
    if not isinstance(seqs, list) or not seqs:
        raise ValueError("Provide 'sequences' (AlphaFold 3 input) or 'sequence'.")
    if len(seqs) > 20:
        raise ValueError("At most 20 entities per request.")
    chains = [_chain(e, i) for i, e in enumerate(seqs)]
    ids = []
    for c in chains:
        cid = next(iter(c.values()))["id"]
        ids.extend(cid if isinstance(cid, list) else [cid])
    if len(set(ids)) != len(ids):
        raise ValueError("Chain ids must be unique.")
    raw_seeds = body.get("model_seeds") if body.get("model_seeds") is not None else body.get("modelSeeds")
    if isinstance(raw_seeds, str):
        raw_seeds = [int(s.strip()) for s in re.split(r"[,;\s]+", raw_seeds) if s.strip()] if raw_seeds.strip() else [1]
    seeds = raw_seeds if raw_seeds is not None else [1]
    if not (isinstance(seeds, list) and 1 <= len(seeds) <= 10 and all(isinstance(s, int) and not isinstance(s, bool) and 0 <= s < 2**31 for s in seeds)):
        raise ValueError("'model_seeds' must be a list of 1-10 non-negative integers.")
    name = re.sub(r"[^A-Za-z0-9_-]", "_", str(body.get("name") or "phonos_job"))[:60] or "phonos_job"
    pipeline = _coerce_bool(body.get("run_data_pipeline"), default=databases_present())
    if pipeline and not databases_present():
        raise ValueError(f"run_data_pipeline needs the genetic databases mounted at {DB_DIR}.")
    if not pipeline:
        # MSA-free unless the caller supplied MSAs: AlphaFold 3 needs the fields to be present.
        for c in chains:
            kind, ent = next(iter(c.items()))
            if kind == "protein":
                ent.setdefault("unpairedMsa", "")
                ent.setdefault("pairedMsa", "")
                ent.setdefault("templates", [])
            elif kind == "rna":
                ent.setdefault("unpairedMsa", "")
    fold_input = {"name": name, "modelSeeds": seeds, "sequences": chains, "dialect": "alphafold3", "version": 2}
    if body.get("bondedAtomPairs"):
        fold_input["bondedAtomPairs"] = body["bondedAtomPairs"]
    if body.get("userCCD"):
        fold_input["userCCD"] = body["userCCD"]
    return fold_input, pipeline


def command(json_path, out_dir, pipeline):
    model_dir = active_model_dir() or MODELS
    cmd = ["python", os.path.join(AF3_DIR, "run_alphafold.py"), f"--json_path={json_path}",
           f"--model_dir={model_dir}", f"--output_dir={out_dir}"]
    if pipeline:
        cmd.append(f"--db_dir={DB_DIR}")
    else:
        cmd.append("--norun_data_pipeline")
    return cmd


def infer(body):
    fold_input, pipeline = build_input(body)
    work = tempfile.mkdtemp(prefix="af3-")
    try:
        json_path = os.path.join(work, "input.json")
        with open(json_path, "w", encoding="utf-8") as fh:
            json.dump(fold_input, fh)
        out_dir = os.path.join(work, "out")
        proc = subprocess.run(command(json_path, out_dir, pipeline), cwd=AF3_DIR, capture_output=True,
                              text=True, timeout=TIMEOUT_S, check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"run_alphafold.py failed (exit {proc.returncode}): {(proc.stderr or proc.stdout)[-1500:]}")
        name = fold_input["name"].lower()
        cifs = sorted(glob.glob(os.path.join(out_dir, "**", f"{name}_model.cif"), recursive=True)) or \
            sorted(glob.glob(os.path.join(out_dir, "**", "*_model.cif"), recursive=True))
        if not cifs:
            raise RuntimeError("AlphaFold 3 finished but wrote no model.cif.")
        with open(cifs[0], encoding="utf-8") as fh:
            structure = fh.read()
        confidences = {}
        summary = glob.glob(os.path.join(os.path.dirname(cifs[0]), "*summary_confidences.json"))
        if summary:
            with open(summary[0], encoding="utf-8") as fh:
                confidences = json.load(fh)
        return {"structures": [{"format": "mmcif", "structure": structure}], "confidences": confidences,
                "data_pipeline": pipeline}
    finally:
        shutil.rmtree(work, ignore_errors=True)


app = create_app("AlphaFold 3", API_PATH, load, infer)
