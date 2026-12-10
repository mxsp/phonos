"""ThermoMPNN (Kuhlman-Lab/ThermoMPNN, MIT) — structure-based protein stability (ddG) prediction.

POST /biology/kuhlman/thermompnn/predict
  {
    "input_pdb": "ATOM ...",           # PDB or mmCIF text (Boltz-2 / OpenFold3 / Chai-1 / AF3 CIFs auto-converted)
    "chain": "A",                      # optional; defaults to first protein chain
    "mutations": "A15V, K42E",         # optional point mutations (PDB residue numbers); empty = full SSM
    "positions": "10-20, 42",          # optional PDB residue subset for SSM (ignored when mutations is set)
    "exclude_cysteine": false,         # exclude mutations to Cys from top stabilizing picks
    "top_k": 20,                       # top stabilizing variants to return (with full mutant sequences)
    "include_all_mutations": false     # include flat per-mutation table even in SSM mode
  }
->
  {
    "model": "thermompnn",
    "checkpoint": "thermoMPNN_default.pt",
    "chain": "A",
    "mode": "ssm" | "targeted",
    "units": "kcal/mol",
    "ddg_sign_convention": "negative_is_stabilizing",
    "sequence_length": L,
    "wildtype_sequence": "...",
    "num_mutations_scored": N,
    "top_stabilizing": [{"rank": 1, "mutation": "S11W", ..., "ddg": -1.23, "sequence": "..."}],
    "per_position": [{"pdb_resnum": "11", "seq_index": 10, "wildtype": "S", "best_mutation": "S11W", "best_ddg": -1.23, "ddg_by_aa": {...}}],
    "mutations": [...]                 # included in targeted mode or when include_all_mutations=true
  }
"""
from dataclasses import dataclass
import io
import math
import os
import re
import sys
import tempfile

from phonos_server import DEVICE, create_app

REPO = os.environ.get("PHONOS_THERMOMPNN_REPO", "/opt/ThermoMPNN")
CHECKPOINT_NAME = "thermoMPNN_default.pt"
ALPHABET = "ACDEFGHIKLMNPQRSTVWY"
MAX_RESIDUES = 2000
MAX_MUTATIONS = 40000

_AA3_TO_1 = {
    "ALA": "A", "ARG": "R", "ASN": "N", "ASP": "D", "CYS": "C",
    "GLN": "Q", "GLU": "E", "GLY": "G", "HIS": "H", "ILE": "I",
    "LEU": "L", "LYS": "K", "MET": "M", "PHE": "F", "PRO": "P",
    "SER": "S", "THR": "T", "TRP": "W", "TYR": "Y", "VAL": "V",
    "MSE": "M",
}
_CHAIN_RE = re.compile(r"^[A-Za-z0-9]$")
_MUT_RE = re.compile(r"^(?:([A-Za-z0-9])[:_])?([ACDEFGHIKLMNPQRSTVWY])(-?\d+[A-Za-z]?)([ACDEFGHIKLMNPQRSTVWY])$")
_POS_TOKEN_RE = re.compile(r"^(-?\d+[A-Za-z]?)$")
_POS_RANGE_RE = re.compile(r"^(-?\d+)-(-?\d+)$")

STATE = {"model": None, "alt_parse_pdb": None}


@dataclass
class MutationSpec:
    """Matches ThermoMPNN TransferModel's Mutation attributes without importing datasets.py."""
    position: int
    wildtype: str
    mutation: str
    ddG: float | None = None
    pdb: str = ""


def _build_model_config(repo_dir):
    from omegaconf import OmegaConf

    return OmegaConf.create({
        "platform": {"thermompnn_dir": repo_dir},
        "training": {"num_workers": 0, "learn_rate": 0.001, "epochs": 100, "lr_schedule": True},
        "model": {
            "hidden_dims": [64, 32],
            "subtract_mut": True,
            "num_final_layers": 2,
            "freeze_weights": True,
            "load_pretrained": True,
            "lightattn": True,
            "lr_schedule": True,
        },
    })


def load():
    import torch

    if REPO not in sys.path:
        sys.path.insert(0, REPO)

    if DEVICE != "cuda":
        torch.set_num_threads(max(1, os.cpu_count() or 1))

    from protein_mpnn_utils import alt_parse_PDB
    from transfer_model import TransferModel

    ckpt_path = os.path.join(REPO, "models", CHECKPOINT_NAME)
    if not os.path.isfile(ckpt_path):
        raise FileNotFoundError(f"ThermoMPNN checkpoint not found at {ckpt_path}")

    cfg = _build_model_config(REPO)

    # PyTorch 2.6+ defaults torch.load to weights_only=True; upstream checkpoints store
    # OmegaConf/dict metadata alongside tensors. Temporarily allow full loading of bundled MIT files.
    orig_load = torch.load

    def _compat_load(*args, **kwargs):
        kwargs.setdefault("weights_only", False)
        return orig_load(*args, **kwargs)

    torch.load = _compat_load
    try:
        model = TransferModel(cfg)
        raw = torch.load(ckpt_path, map_location="cpu")
    finally:
        torch.load = orig_load

    state_dict = raw.get("state_dict", raw) if isinstance(raw, dict) else raw
    if any(k.startswith("model.") for k in state_dict):
        state_dict = {k[len("model."):]: v for k, v in state_dict.items() if k.startswith("model.")}
    model.load_state_dict(state_dict, strict=True)
    model.eval()
    if DEVICE == "cuda" and torch.cuda.is_available():
        model = model.cuda()

    STATE["model"] = model
    STATE["alt_parse_pdb"] = alt_parse_PDB


def _as_bool(value, default):
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"Expected boolean value, got {value!r}.")


def _as_int(value, default, lo, hi, name):
    if value is None or value == "":
        return default
    try:
        n = int(float(value))
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"'{name}' must be a number.") from None
    if not lo <= n <= hi:
        raise ValueError(f"'{name}' must be between {lo} and {hi}.")
    return n


def _is_cif(text):
    head = text.lstrip()[:2000]
    return head.startswith("data_") or "_atom_site." in head


def _cif_to_pdb(cif_text):
    from Bio.PDB import MMCIFParser, PDBIO

    parser = MMCIFParser(QUIET=True)
    structure = parser.get_structure("in", io.StringIO(cif_text))
    # Map multi-character mmCIF chain IDs cleanly to single-char PDB chain IDs if needed.
    used = set()
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
    for model in structure:
        for chain in model:
            cid = str(chain.id or "A").strip()
            if len(cid) == 1 and cid not in used:
                used.add(cid)
            else:
                new_id = next((c for c in alphabet if c not in used), None)
                if new_id is None:
                    raise ValueError("Structure has too many chains to convert from mmCIF to PDB.")
                chain.id = new_id
                used.add(new_id)
    out = io.StringIO()
    writer = PDBIO()
    writer.set_structure(structure)
    writer.save(out)
    return out.getvalue()


def normalize_structure(raw_text):
    text = str(raw_text or "")
    if not text.strip():
        raise ValueError("'input_pdb' is required (PDB or mmCIF structure).")
    if _is_cif(text):
        pdb_text = _cif_to_pdb(text)
    elif "ATOM  " in text or text.lstrip().startswith(("ATOM", "HEADER", "MODEL", "REMARK", "HETATM")):
        pdb_text = text
    else:
        raise ValueError("'input_pdb' must be a valid PDB or mmCIF structure.")
    if "\nATOM  " not in "\n" + pdb_text:
        raise ValueError("No ATOM records found in the input structure.")
    return pdb_text


def extract_chain_residue_map(pdb_text, chain=None):
    """Mirror ThermoMPNN's alt_parse_PDB_biounits indexing to map 0-based seq_index <-> PDB resnum."""
    chains_order = []
    per_chain = {}  # chain_id -> {resn_int: {ins_code: (resname3, raw_resnum)}}
    for line in pdb_text.splitlines():
        rec = line[:6]
        if rec == "HETATM" and line[17:20] == "MSE":
            resname = "MET"
        elif line[:4] == "ATOM":
            resname = line[17:20].strip().upper()
        else:
            continue
        if resname not in _AA3_TO_1:
            continue
        ch = line[21:22].strip() or "A"
        if ch not in per_chain:
            per_chain[ch] = {}
            chains_order.append(ch)
        raw_resnum = line[22:27].strip()
        if not raw_resnum:
            continue
        if raw_resnum[-1].isalpha():
            ins, resn_int = raw_resnum[-1], int(raw_resnum[:-1]) - 1
        else:
            ins, resn_int = "", int(raw_resnum) - 1
        per_chain[ch].setdefault(resn_int, {}).setdefault(ins, (resname, raw_resnum))

    if not chains_order:
        raise ValueError("No standard protein residues found in the input structure.")

    chosen = chain or chains_order[0]
    if chosen not in per_chain:
        raise ValueError(f"Chain {chosen!r} not found in structure (available chains: {', '.join(chains_order)}).")

    seq_dict = per_chain[chosen]
    min_resn, max_resn = min(seq_dict), max(seq_dict)
    index_to_res = {}
    resnum_to_index = {}
    idx = 0
    for resn in range(min_resn, max_resn + 1):
        if resn in seq_dict:
            for ins in sorted(seq_dict[resn]):
                resname3, raw_resnum = seq_dict[resn][ins]
                aa1 = _AA3_TO_1[resname3]
                index_to_res[idx] = (raw_resnum, aa1)
                resnum_to_index[raw_resnum] = (idx, aa1)
                idx += 1
        else:
            idx += 1

    if idx > MAX_RESIDUES:
        raise ValueError(f"Chain {chosen} spans {idx} residue positions (max {MAX_RESIDUES}).")
    return chosen, index_to_res, resnum_to_index


def parse_mutations_text(raw_text, chain):
    if raw_text is None:
        return []
    if isinstance(raw_text, list):
        tokens = [str(x).strip() for x in raw_text if str(x or "").strip()]
    else:
        tokens = [t.strip() for t in re.split(r"[\s,;]+", str(raw_text)) if t.strip()]
    parsed = []
    seen = set()
    for tok in tokens:
        m = _MUT_RE.match(tok.upper())
        if not m:
            raise ValueError(
                f"Invalid mutation {tok!r}. Use format like 'A15V' or 'A:A15V' (wildtype + PDB position + mutant)."
            )
        mut_chain, wt, resnum, mut_aa = m.groups()
        if mut_chain and chain and mut_chain != chain:
            raise ValueError(f"Mutation {tok!r} specifies chain {mut_chain}, but target chain is {chain}.")
        key = (wt, resnum, mut_aa)
        if key not in seen:
            seen.add(key)
            parsed.append({"chain": mut_chain or chain, "wt": wt, "pdb_resnum": resnum, "mut": mut_aa})
    return parsed


def parse_positions_text(raw_text):
    if raw_text is None or str(raw_text).strip() == "":
        return None
    if isinstance(raw_text, list):
        tokens = [str(x).strip() for x in raw_text if str(x or "").strip()]
    else:
        tokens = [t.strip() for t in re.split(r"[\s,;]+", str(raw_text)) if t.strip()]
    out = set()
    for tok in tokens:
        r = _POS_RANGE_RE.match(tok)
        if r:
            start, end = int(r.group(1)), int(r.group(2))
            if end < start or (end - start) > MAX_RESIDUES:
                raise ValueError(f"Invalid position range {tok!r}.")
            for n in range(start, end + 1):
                out.add(str(n))
        elif _POS_TOKEN_RE.match(tok):
            out.add(tok.upper())
        else:
            raise ValueError(f"Invalid position {tok!r}. Use PDB residue numbers or ranges like '12, 15-20, 42'.")
    return out


def parse(body):
    if not isinstance(body, dict):
        raise ValueError("Request body must be a JSON object.")
    raw_struct = body.get("input_pdb") or body.get("structure") or body.get("pdb")
    pdb_text = normalize_structure(raw_struct)

    chain_raw = str(body.get("chain") or "").strip()
    if chain_raw and not _CHAIN_RE.match(chain_raw):
        raise ValueError(f"Invalid chain ID {chain_raw!r}: use a single letter or digit (e.g. 'A').")

    targeted = parse_mutations_text(body.get("mutations"), chain_raw or None)
    if not chain_raw and targeted and targeted[0]["chain"]:
        chain_raw = targeted[0]["chain"]

    positions = parse_positions_text(body.get("positions")) if not targeted else None
    exclude_cys = _as_bool(body.get("exclude_cysteine"), False)
    top_k = _as_int(body.get("top_k"), 20, 1, 200, "top_k")
    include_all = _as_bool(body.get("include_all_mutations"), False)

    return {
        "pdb_text": pdb_text,
        "chain": chain_raw or None,
        "mutations": targeted,
        "positions": positions,
        "exclude_cysteine": exclude_cys,
        "top_k": top_k,
        "include_all_mutations": include_all,
    }


def _build_mutant_sequence(seq_chars, seq_idx, mut_aa):
    out = list(seq_chars)
    out[seq_idx] = mut_aa
    return "".join(ch for ch in out if ch != "-")


def _round_ddg(value):
    num = float(value)
    if not math.isfinite(num):
        return None
    return round(num, 4)


def infer(body):
    from contextlib import nullcontext

    try:
        import torch
        no_grad = torch.no_grad
    except ImportError:
        no_grad = nullcontext

    spec = parse(body)
    model = STATE["model"]
    alt_parse_pdb = STATE["alt_parse_pdb"]
    if model is None or alt_parse_pdb is None:
        raise RuntimeError("ThermoMPNN model is not loaded.")

    chain, index_to_res, resnum_to_index = extract_chain_residue_map(spec["pdb_text"], spec["chain"])

    with tempfile.NamedTemporaryFile("w", suffix=".pdb", delete=False) as fh:
        fh.write(spec["pdb_text"])
        tmp_path = fh.name

    try:
        parsed_pdb = alt_parse_pdb(tmp_path, [chain])
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass

    if not parsed_pdb or not parsed_pdb[0].get("seq"):
        raise ValueError(f"Could not parse backbone coordinates for chain {chain!r}.")

    seq = parsed_pdb[0]["seq"]
    pdb_name = parsed_pdb[0].get("name", "input")

    mut_objs = []
    mut_meta = []

    if spec["mutations"]:
        mode = "targeted"
        for item in spec["mutations"]:
            resnum = item["pdb_resnum"]
            if resnum not in resnum_to_index:
                raise ValueError(f"Residue {resnum} not found in chain {chain}.")
            seq_idx, actual_wt = resnum_to_index[resnum]
            if seq_idx >= len(seq) or seq[seq_idx] == "-":
                raise ValueError(f"Residue {resnum} in chain {chain} is missing backbone atoms.")
            if actual_wt != item["wt"]:
                raise ValueError(
                    f"Wildtype mismatch at chain {chain} residue {resnum}: expected {actual_wt}, got {item['wt']}."
                )
            mut_objs.append(MutationSpec(position=seq_idx, wildtype=actual_wt, mutation=item["mut"], pdb=pdb_name))
            mut_meta.append((seq_idx, resnum, actual_wt, item["mut"]))
    else:
        mode = "ssm"
        pos_filter = spec["positions"]
        if pos_filter is not None:
            missing = sorted(p for p in pos_filter if p not in resnum_to_index)
            if missing:
                raise ValueError(f"Requested position(s) not found in chain {chain}: {', '.join(missing[:10])}.")
        for seq_idx, wt in enumerate(seq):
            if wt == "-" or wt not in ALPHABET or seq_idx not in index_to_res:
                continue
            resnum, _ = index_to_res[seq_idx]
            if pos_filter is not None and resnum not in pos_filter:
                continue
            for mut_aa in ALPHABET:
                if mut_aa == wt:
                    continue
                mut_objs.append(MutationSpec(position=seq_idx, wildtype=wt, mutation=mut_aa, pdb=pdb_name))
                mut_meta.append((seq_idx, resnum, wt, mut_aa))

    if not mut_objs:
        raise ValueError("No valid mutations to score for the selected chain and positions.")
    if len(mut_objs) > MAX_MUTATIONS:
        raise ValueError(f"Too many mutations ({len(mut_objs)}); max {MAX_MUTATIONS} per request.")

    with no_grad():
        preds, _ = model(parsed_pdb, mut_objs)

    records = []
    per_pos = {}
    for (seq_idx, resnum, wt, mut_aa), out in zip(mut_meta, preds):
        if out is None:
            continue
        raw_ddg = out["ddG"].detach().cpu().item() if hasattr(out["ddG"], "detach") else float(out["ddG"])
        ddg = _round_ddg(raw_ddg)
        label = f"{wt}{resnum}{mut_aa}"
        rec = {
            "mutation": label,
            "wildtype": wt,
            "pdb_resnum": resnum,
            "seq_index": seq_idx,
            "mutant": mut_aa,
            "ddg": ddg,
        }
        records.append(rec)
        bucket = per_pos.setdefault(seq_idx, {
            "pdb_resnum": resnum,
            "seq_index": seq_idx,
            "wildtype": wt,
            "ddg_by_aa": {},
        })
        bucket["ddg_by_aa"][mut_aa] = ddg

    # Rank stabilizing mutations (most negative ddG first).
    rankable = [
        r for r in records
        if r["ddg"] is not None and (not spec["exclude_cysteine"] or r["mutant"] != "C")
    ]
    rankable.sort(key=lambda r: r["ddg"])

    top_stabilizing = []
    for rank, rec in enumerate(rankable[:spec["top_k"]], 1):
        entry = dict(rec)
        entry["rank"] = rank
        entry["sequence"] = _build_mutant_sequence(seq, rec["seq_index"], rec["mutant"])
        top_stabilizing.append(entry)

    per_position = []
    for seq_idx in sorted(per_pos):
        bucket = per_pos[seq_idx]
        cands = [
            (aa, val) for aa, val in bucket["ddg_by_aa"].items()
            if val is not None and (not spec["exclude_cysteine"] or aa != "C")
        ]
        if cands:
            best_aa, best_val = min(cands, key=lambda kv: kv[1])
            bucket["best_mutation"] = f"{bucket['wildtype']}{bucket['pdb_resnum']}{best_aa}"
            bucket["best_ddg"] = best_val
        else:
            bucket["best_mutation"] = None
            bucket["best_ddg"] = None
        per_position.append(bucket)

    wt_seq = seq.replace("-", "")
    response = {
        "model": "thermompnn",
        "checkpoint": CHECKPOINT_NAME,
        "chain": chain,
        "mode": mode,
        "units": "kcal/mol",
        "ddg_sign_convention": "negative_is_stabilizing",
        "sequence_length": len(wt_seq),
        "wildtype_sequence": wt_seq,
        "num_mutations_scored": len(records),
        "top_stabilizing": top_stabilizing,
        "per_position": per_position,
    }
    if mode == "targeted" or spec["include_all_mutations"]:
        response["mutations"] = records
    return response


app = create_app("ThermoMPNN", "/biology/kuhlman/thermompnn/predict", load, infer)
