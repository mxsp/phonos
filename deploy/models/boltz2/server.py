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
    # A tiny prediction downloads the weights, so "ready" really means ready.
    infer(WARMUP)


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
            msa = str(p.get("msa") or "").strip()
            if msa.startswith(">"):
                msa_path = os.path.join(workdir, f"msa_{index}.a3m")
                with open(msa_path, "w") as fh:
                    fh.write(msa + "\n")
                entry["msa"] = msa_path
            elif not USE_MSA_SERVER:
                entry["msa"] = "empty"
        sequences.append({kind: entry})

    ligand_ids = []
    for index, lig in enumerate(ligands):
        entry = {"id": str(lig.get("id") or f"L{index + 1}")}
        if lig.get("smiles"):
            entry["smiles"] = str(lig["smiles"])
        elif lig.get("ccd"):
            entry["ccd"] = str(lig["ccd"])
        else:
            raise ValueError("Each ligand needs 'smiles' or 'ccd'.")
        ligand_ids.append(entry["id"])
        sequences.append({"ligand": entry})

    spec = {"version": 1, "sequences": sequences}
    if body.get("predict_affinity") and ligand_ids:
        spec["properties"] = [{"affinity": {"binder": ligand_ids[0]}}]
    return spec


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
        cmd = ["boltz", "predict", spec_path, "--out_dir", out_dir, "--cache", CACHE,
               "--output_format", "mmcif",
               "--recycling_steps", str(int(float(body.get("recycling_steps") or 3))),
               "--sampling_steps", str(int(float(body.get("sampling_steps") or 50))),
               "--diffusion_samples", str(int(float(body.get("diffusion_samples") or 1))),
               "--accelerator", "gpu" if DEVICE == "cuda" else "cpu"]
        if USE_MSA_SERVER:
            cmd.append("--use_msa_server")
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=6 * 3600)
        if out.returncode != 0:
            raise RuntimeError((out.stderr or out.stdout)[-3000:] or "boltz failed")
        structures = []
        for path in sorted(glob.glob(os.path.join(out_dir, "**", "*_model_*.cif"), recursive=True)):
            with open(path) as fh:
                structures.append({"format": "mmcif", "name": os.path.basename(path), "structure": fh.read()})
        confidence = _read_json("confidence_*.json", out_dir)
        affinity = _read_json("affinity_*.json", out_dir)
    if not structures:
        raise RuntimeError("Boltz produced no structures")
    return {
        "structures": structures,
        "confidence_scores": [c.get("confidence_score") for c in confidence],
        "ptm_scores": [c.get("ptm") for c in confidence],
        "iptm_scores": [c.get("iptm") for c in confidence],
        "complex_plddt_scores": [c.get("complex_plddt") for c in confidence],
        "affinities": affinity[0] if affinity else None,
    }


app = create_app("Boltz-2", "/biology/mit/boltz2/predict", load, infer)
