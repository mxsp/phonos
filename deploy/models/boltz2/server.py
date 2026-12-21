"""Boltz-2 (jwohlwend/boltz, MIT) behind the NVIDIA Boltz-2 API shape.

Privacy: the public ColabFold MSA server is OFF by default, because enabling it sends
your protein sequences to a third party. Without an MSA, Boltz runs in single-sequence
mode (less accurate). Opt in with ``-e PHONOS_BOLTZ_MSA_SERVER=1``.
"""
import glob
import json
import os
import subprocess
import tempfile

from phonos_server import DEVICE, create_app

CACHE = os.environ.get("BOLTZ_CACHE_DIR", "/cache/boltz")
USE_MSA_SERVER = os.environ.get("PHONOS_BOLTZ_MSA_SERVER", "0") == "1"
WARMUP = {"polymers": [{"id": "A", "molecule_type": "protein", "sequence": "MKTAYIAKQR"}],
          "recycling_steps": 1, "sampling_steps": 10, "diffusion_samples": 1}


def load():
    os.makedirs(CACHE, exist_ok=True)
    sentinel = os.path.join(CACHE, ".warmup_ok")
    # Skip the slow dummy warmup only when a prior warmup (or full S3 weight sync) completed cleanly.
    if os.environ.get("PHONOS_SKIP_WARMUP_IF_CACHED") == "1" and (
        os.path.isfile(sentinel) or os.path.isfile(os.path.join(CACHE, ".phonos_cached"))
    ):
        return
    # A tiny prediction downloads the weights, so "ready" really means ready.
    infer(WARMUP)
    try:
        tmp = sentinel + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write("ok\n")
        os.replace(tmp, sentinel)
    except OSError:
        pass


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


def _extract_msa_text(msa_obj):
    """Extract A3M/FASTA alignment text from a string or NVIDIA NIM nested ``msa`` dict."""
    if not msa_obj:
        return ""
    if isinstance(msa_obj, str):
        return msa_obj.strip()
    if isinstance(msa_obj, dict):
        if isinstance(msa_obj.get("alignment"), str) and msa_obj["alignment"].strip():
            return msa_obj["alignment"].strip()
        parts = []
        for sub in msa_obj.values():
            found = _extract_msa_text(sub)
            if found:
                parts.append(found)
        if parts:
            return "\n".join(parts)
    return ""


def _format_affinities(affinity_list, spec):
    """Return ligand-keyed ``affinities`` dict compatible with NVIDIA Boltz-2 NIM and ``boltz2_worker.py``."""
    if not affinity_list:
        return {}
    binder = None
    for prop in (spec.get("properties") or []):
        if isinstance(prop, dict) and isinstance(prop.get("affinity"), dict) and prop["affinity"].get("binder"):
            binder = str(prop["affinity"]["binder"])
            break
    if not binder:
        for seq_item in (spec.get("sequences") or []):
            if isinstance(seq_item, dict) and isinstance(seq_item.get("ligand"), dict) and seq_item["ligand"].get("id"):
                binder = str(seq_item["ligand"]["id"])
                break
    binder = binder or "L"
    raw = affinity_list[0]
    if not isinstance(raw, dict):
        return {}
    if raw and all(isinstance(v, dict) for v in raw.values()):
        return raw
    formatted = {}
    for k, v in raw.items():
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            formatted[k] = [float(v)]
        else:
            formatted[k] = v
    return {binder: formatted}


def build_spec(body, workdir):
    polymers = body.get("polymers")
    if not polymers and body.get("sequence"):  # flat form used by the custom-model runner
        polymers = [{"id": "A", "molecule_type": "protein", "sequence": str(body["sequence"])}]
    ligands = list(body.get("ligands") or [])
    if not ligands and str(body.get("ligand_smiles") or "").strip():
        ligands = [{"id": "L", "smiles": str(body["ligand_smiles"]).strip()}]
    if not polymers:
        raise ValueError("'polymers' (or 'sequence') is required.")
    if body.get("constraints"):
        raise ValueError("Constraints are not supported by this self-hosted container.")

    sequences = []
    for index, p in enumerate(polymers):
        if p.get("structure"):
            raise ValueError("Structure/template inputs are not supported by this self-hosted container.")
        if p.get("modifications"):
            raise ValueError("Residue modifications are not supported by this self-hosted container.")
        kind = str(p.get("molecule_type") or "protein").lower()
        if kind not in ("protein", "dna", "rna"):
            raise ValueError(f"Unknown molecule_type '{kind}'.")
        seq = "".join(str(p.get("sequence") or "").split()).upper()
        if not seq.isalpha():
            raise ValueError("Every polymer needs a sequence.")
        entry = {"id": str(p.get("id") or chr(65 + index)), "sequence": seq}
        if p.get("cyclic"):
            entry["cyclic"] = True
        if kind == "protein":
            msa = _extract_msa_text(p.get("msa"))
            if msa.startswith(">"):
                msa_path = os.path.join(workdir, f"msa_{index}.a3m")
                with open(msa_path, "w") as fh:
                    fh.write(msa + "\n")
                entry["msa"] = msa_path
            elif not USE_MSA_SERVER:
                entry["msa"] = "empty"
        sequences.append({kind: entry})

    ligand_ids = []
    affinity_binder = None
    for index, lig in enumerate(ligands):
        entry = {"id": str(lig.get("id") or f"L{index + 1}")}
        if lig.get("predict_affinity"):  # NVIDIA shape: the flag sits on the ligand
            affinity_binder = entry["id"]
        if lig.get("smiles"):
            entry["smiles"] = str(lig["smiles"])
        elif lig.get("ccd"):
            entry["ccd"] = str(lig["ccd"])
        else:
            raise ValueError("Each ligand needs 'smiles' or 'ccd'.")
        ligand_ids.append(entry["id"])
        sequences.append({"ligand": entry})

    spec = {"version": 1, "sequences": sequences}
    if _flag(body.get("predict_affinity"), False) and ligand_ids and not affinity_binder:  # flat form
        affinity_binder = ligand_ids[0]
    if affinity_binder:
        spec["properties"] = [{"affinity": {"binder": affinity_binder}}]
    return spec


def _number(body, key, default, cast=float, low=None, high=None):
    value = body.get(key)
    if value is None or value == "":
        return default
    try:
        value = cast(float(value))
    except (TypeError, ValueError):
        raise ValueError(f"'{key}' must be a number.")
    if (low is not None and value < low) or (high is not None and value > high):
        raise ValueError(f"'{key}' must be between {low} and {high}.")
    return value


def build_command(body, spec_path, out_dir):
    """``boltz predict`` arguments for the NVIDIA Boltz-2 request options (boltz 2.x CLI)."""
    cmd = ["boltz", "predict", spec_path, "--out_dir", out_dir, "--cache", CACHE,
           "--output_format", "mmcif",
           "--recycling_steps", str(_number(body, "recycling_steps", 3, int, 1, 10)),
           "--sampling_steps", str(_number(body, "sampling_steps", 50, int, 10, 1000)),
           "--diffusion_samples", str(_number(body, "diffusion_samples", 1, int, 1, 10)),
           "--step_scale", str(_number(body, "step_scale", 1.638, float, 0.5, 5.0)),
           "--sampling_steps_affinity", str(_number(body, "sampling_steps_affinity", 200, int, 10, 1000)),
           "--diffusion_samples_affinity", str(_number(body, "diffusion_samples_affinity", 5, int, 1, 10)),
           "--num_workers", "0",
           "--accelerator", "gpu" if DEVICE == "cuda" else "cpu"]
    if not _flag(body.get("without_potentials"), False):
        cmd.append("--use_potentials")
    if _flag(body.get("write_full_pae"), False):
        cmd.append("--write_full_pae")
    if _flag(body.get("affinity_mw_correction"), False):
        cmd.append("--affinity_mw_correction")
    if body.get("seed") not in (None, ""):
        cmd += ["--seed", str(_number(body, "seed", 0, int, 0, 2**31 - 1))]
    if USE_MSA_SERVER:
        cmd.append("--use_msa_server")
    return cmd


def _read_pae(root):
    """Full PAE matrices (``pae_*_model_*.npz``), as nested lists like the NVIDIA API returns."""
    paths = sorted(glob.glob(os.path.join(root, "**", "pae_*_model_*.npz"), recursive=True))
    if not paths:
        return None
    import numpy as np

    return [np.load(path)["pae"].round(3).tolist() for path in paths]


def _read_json(pattern, root):
    out = []
    for path in sorted(glob.glob(os.path.join(root, "**", pattern), recursive=True)):
        with open(path) as fh:
            out.append(json.load(fh))
    return out


def infer(body):
    with tempfile.TemporaryDirectory() as tmp:
        spec = build_spec(body, tmp)
        spec_path = os.path.join(tmp, "input.yaml")
        with open(spec_path, "w") as fh:
            json.dump(spec, fh)  # JSON is valid YAML
        out_dir = os.path.join(tmp, "out")
        cmd = build_command(body, spec_path, out_dir)
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=6 * 3600)
        if out.returncode != 0:
            raise RuntimeError((out.stderr or out.stdout)[-3000:] or "boltz failed")
        structures = []
        for path in sorted(glob.glob(os.path.join(out_dir, "**", "*_model_*.cif"), recursive=True)):
            with open(path) as fh:
                structures.append({"format": "mmcif", "name": os.path.basename(path), "structure": fh.read()})
        confidence = _read_json("confidence_*.json", out_dir)
        affinity = _read_json("affinity_*.json", out_dir)
        pae = _read_pae(out_dir) if body.get("write_full_pae") else None
    if not structures:
        raise RuntimeError("Boltz produced no structures")
    return {
        "structures": structures,
        "confidence_scores": [c.get("confidence_score") for c in confidence],
        "ptm_scores": [c.get("ptm") for c in confidence],
        "iptm_scores": [c.get("iptm") for c in confidence],
        "complex_plddt_scores": [c.get("complex_plddt") for c in confidence],
        "affinities": _format_affinities(affinity, spec) if affinity else {},
        **({"pae": pae} if pae else {}),
    }


app = create_app("Boltz-2", "/biology/mit/boltz2/predict", load, infer)
