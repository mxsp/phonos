"""Chai-1 (chaidiscovery/chai-lab, Apache-2.0) biomolecular complex prediction.

POST /biology/chaidiscovery/chai1/predict
  {"sequence": "MKT...", "additional_chains": "dna:ACGT...", "ligand_smiles": "CCO",
   "num_trunk_recycles": 3, "num_diffn_timesteps": 200, "seed": 42}
-> {"structures": [{"structure": "<mmCIF text>", "format": "cif", "model_idx": ..., "scores": {...}}, ...],
    "scores": [{"model_idx": ..., "aggregate_score": ..., "ptm": ..., "iptm": ...}, ...]}
"""
import glob
import os
import re
import tempfile
from pathlib import Path

from phonos_server import DEVICE, create_app

MAX_LEN = 2000
_SMILES = re.compile(r"^[A-Za-z0-9@+\-\[\]()=#$%/\\.:*~]{1,400}$")
_NA_CHARS = {"dna": set("ACGTN"), "rna": set("ACGUN")}


def clean_sequence(seq):
    seq = "".join(str(seq or "").split()).upper()
    if not seq or not seq.isalpha():
        raise ValueError("'sequence' must contain amino-acid letters only.")
    if len(seq) > MAX_LEN:
        raise ValueError(f"Sequence too long (max {MAX_LEN} residues).")
    return seq


def _int_param(body, key, default, low, high):
    val = body.get(key)
    if val in (None, ""):
        return default
    try:
        n = int(float(val))
    except (TypeError, ValueError):
        raise ValueError(f"'{key}' must be an integer.") from None
    if not low <= n <= high:
        raise ValueError(f"'{key}' must be between {low} and {high}.")
    return n


def build_fasta(body):
    raw_seq = str(body.get("sequence") or "").strip()
    parts = [p.strip() for p in raw_seq.split(":") if p.strip()] if ":" in raw_seq else [raw_seq]
    entries = []
    total_len = 0
    for idx, part in enumerate(parts):
        seq = clean_sequence(part)
        total_len += len(seq)
        name = chr(65 + idx) if idx < 26 else f"P{idx + 1}"
        entries.append((f">protein|name={name}", seq))

    extra = str(body.get("additional_chains") or "").strip()
    if extra:
        for line in extra.splitlines():
            ln = line.strip()
            if not ln or ln.startswith("#"):
                continue
            if ":" in ln:
                kind_raw, seq_raw = ln.split(":", 1)
                kind = kind_raw.strip().lower()
            else:
                kind, seq_raw = "protein", ln
            if kind == "protein":
                seq = clean_sequence(seq_raw)
                total_len += len(seq)
                entries.append((f">protein|name=P{len(entries) + 1}", seq))
            elif kind in ("dna", "rna"):
                seq = "".join(seq_raw.split()).upper()
                if not seq or not set(seq) <= _NA_CHARS[kind]:
                    raise ValueError(f"Invalid {kind} sequence in additional_chains.")
                total_len += len(seq)
                entries.append((f">{kind}|name={kind[0].upper()}{len(entries) + 1}", seq))
            elif kind == "glycan":
                gly = seq_raw.strip()
                if not gly or len(gly) > 200 or any(c in gly for c in ";\r\n"):
                    raise ValueError("Invalid glycan specification in additional_chains.")
                entries.append((f">glycan|name=G{len(entries) + 1}", gly))
            else:
                raise ValueError(f"Unknown entity type '{kind}' in additional_chains (use protein, dna, rna, or glycan).")

    if total_len > MAX_LEN:
        raise ValueError(f"Total residue length {total_len} exceeds limit ({MAX_LEN}).")

    smiles_raw = str(body.get("ligand_smiles") or "").strip()
    if smiles_raw:
        ligs = [s.strip() for s in re.split(r"[\r\n,]+", smiles_raw) if s.strip()]
        for idx, smiles in enumerate(ligs):
            if not _SMILES.match(smiles):
                raise ValueError("'ligand_smiles' is not a valid SMILES string.")
            lname = "L" if len(ligs) == 1 else f"L{idx + 1}"
            entries.append((f">ligand|name={lname}", smiles))

    return "".join(f"{hdr}\n{seq}\n" for hdr, seq in entries)


def _read_model_scores(out_dir, model_idx):
    """Read Chai-1 ``scores.model_idx_<k>.npz`` metrics (aggregate_score, ptm, iptm, clash flags)."""
    npz_path = Path(out_dir) / f"scores.model_idx_{model_idx}.npz"
    if not npz_path.is_file():
        return {}
    try:
        import numpy as np

        data = np.load(npz_path, allow_pickle=False)
        out = {}
        for key in ("aggregate_score", "ptm", "iptm", "has_inter_chain_clashes"):
            if key in data:
                val = data[key]
                scalar = val.item() if getattr(val, "size", 0) == 1 else val.tolist()
                out[key] = round(float(scalar), 4) if isinstance(scalar, (int, float)) and not isinstance(scalar, bool) else scalar
        return out
    except Exception:
        return {}


def rank_outputs(out_dir):
    """Read all ``pred.model_idx_*.cif`` and rank by ``aggregate_score`` descending."""
    cifs = sorted(glob.glob(os.path.join(out_dir, "pred.model_idx_*.cif")))
    ranked = []
    for path in cifs:
        m = re.search(r"model_idx_(\d+)\.cif$", path)
        idx = int(m.group(1)) if m else len(ranked)
        sc = _read_model_scores(out_dir, idx)
        ranked.append({
            "model_idx": idx,
            "structure": Path(path).read_text(encoding="utf-8"),
            "format": "cif",
            "scores": sc,
        })
    ranked.sort(key=lambda item: (
        item["scores"].get("aggregate_score") is not None,
        item["scores"].get("aggregate_score", float("-inf")),
        -item["model_idx"],
    ), reverse=True)
    return ranked


def load():
    if DEVICE == "cuda":
        import torch

        if not torch.cuda.is_available():
            raise RuntimeError("Chai-1 was built for CUDA (DEVICE=cuda), but torch sees no NVIDIA GPU. "
                               "Pass --gpus all or rebuild with DEVICE=cpu.")
    from chai_lab.chai1 import run_inference  # noqa: F401  (import check)

    try:
        from chai_lab.utils.paths import download_inference_dependencies

        download_inference_dependencies()  # weights into the cache volume
    except ImportError:
        pass


def infer(body):
    import torch
    from chai_lab.chai1 import run_inference

    fasta = build_fasta(body)
    recycles = _int_param(body, "num_trunk_recycles", 3, 1, 10)
    timesteps = _int_param(body, "num_diffn_timesteps", 200, 10, 400)
    seed = _int_param(body, "seed", 42, 0, 2**31 - 1)
    device = torch.device("cuda:0" if DEVICE == "cuda" and torch.cuda.is_available() else "cpu")
    with tempfile.TemporaryDirectory() as work:
        path = Path(work) / "in.fasta"
        path.write_text(fasta, encoding="utf-8")
        out = Path(work) / "out"
        run_inference(fasta_file=path, output_dir=out, num_trunk_recycles=recycles, num_diffn_timesteps=timesteps,
                      seed=seed, device=device, use_esm_embeddings=True)
        ranked = rank_outputs(out)
        if not ranked:
            raise RuntimeError("Chai-1 wrote no structure.")
        return {
            "structures": ranked,
            "scores": [{"model_idx": r["model_idx"], **r["scores"]} for r in ranked],
        }


app = create_app("Chai-1", "/biology/chaidiscovery/chai1/predict", load, infer)
