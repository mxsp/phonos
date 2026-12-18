"""AlphaFold2 through ColabFold (sokrypton/ColabFold, MIT code; AlphaFold2 parameters CC-BY-4.0).

POST /biology/deepmind/alphafold2  {"sequence": "MKT..."}  (other fields of the NVIDIA request are ignored)
-> {"pdbs": ["<PDB text>"]}

Several chains (a complex) are predicted with AlphaFold-Multimer, because Phonos' AlphaFold2-Multimer card is pointed at
this same endpoint: send ``{"sequences": ["CHAIN_A", "CHAIN_B"]}`` (up to 6) or ``{"sequence": "CHAIN_A:CHAIN_B"}``.
The multimer parameters (~3.5 GB more) are downloaded by ColabFold on the first complex request.

Where the multiple sequence alignment comes from (the main quality lever):
* ``PHONOS_MSA_URL`` set: the Phonos ColabFold database container (``POST <url>/v1/msa``). Stays on your network.
  Single chains only: a complex needs paired alignments, which that service does not produce.
* ``PHONOS_COLABFOLD_MSA_SERVER=1``: the public ColabFold server (api.colabfold.com). SENDS THE SEQUENCE OUT.
* neither: no MSA (single sequence). Works, but with clearly lower accuracy.

A request may choose per job with ``"msa_mode"``: ``"colabfold"`` (public server; the sequence leaves, so the caller
must have the user's consent), ``"none"`` (single sequence) or empty/``"auto"`` (the container default above). The answer
says which source was used in ``"msa_mode"``, so a single-sequence result is never mistaken for a full AlphaFold2 run.
"""
import glob
import json
import os
import subprocess
import tempfile
import urllib.request

from phonos_server import DEVICE, create_app

MSA_URL = os.environ.get("PHONOS_MSA_URL", "").strip().rstrip("/")
PUBLIC_MSA = os.environ.get("PHONOS_COLABFOLD_MSA_SERVER", "0") == "1"
MODEL_TYPE = "alphafold2_ptm"
MULTIMER_TYPE = "alphafold2_multimer_v3"
MAX_LEN = 1500  # residues; for a complex this is the total over all chains
MAX_CHAINS = 6  # same limit as the Phonos AlphaFold2-Multimer card


def _int_env(name, default, low, high):
    try:
        return max(low, min(high, int(float(os.environ.get(name, default)))))
    except ValueError:
        return default


RECYCLES = _int_env("PHONOS_AF2_RECYCLES", 3, 0, 12)
MODELS = _int_env("PHONOS_AF2_MODELS", 1, 1, 5)


def clean(seq):
    seq = "".join(str(seq or "").split()).upper()
    if not seq or not seq.isalpha():
        raise ValueError("'sequence' must contain amino-acid letters only.")
    if len(seq) > MAX_LEN:
        raise ValueError(f"Sequence too long (max {MAX_LEN} residues).")
    return seq


def chains_of(body):
    """The chains of a request: ``sequences`` (list, or one per line), else ``sequence`` (``A:B`` = two chains)."""
    raw = body.get("sequences")
    if isinstance(raw, str):
        raw = [ln for ln in raw.replace(",", "\n").splitlines()]
    if not raw:
        raw = str(body.get("sequence") or "").split(":")
    chains = [clean(s) for s in raw if str(s or "").strip()]
    if not chains:
        raise ValueError("'sequence' (or 'sequences') must contain amino-acid letters only.")
    if len(chains) > MAX_CHAINS:
        raise ValueError(f"At most {MAX_CHAINS} chains per request.")
    if sum(map(len, chains)) > MAX_LEN:
        raise ValueError(f"Too many residues in total (max {MAX_LEN}).")
    return chains


MSA_MODES = {"auto": "", "": "", "colabfold": "colabfold", "mmseqs2_uniref_env": "colabfold",
             "none": "none", "single_sequence": "none"}


def msa_choice(body):
    """The per-request MSA choice: ``"colabfold"``, ``"none"`` or ``""`` (container default)."""
    raw = str(body.get("msa_mode") or body.get("msa_source") or "").strip().lower()  # msa_source: Model Library form
    if raw not in MSA_MODES:
        raise ValueError("'msa_mode' must be 'auto', 'colabfold' or 'none'.")
    return MSA_MODES[raw]


def plan(seq, work, choice=""):
    """Write the ColabFold input and return ``(input_path, extra_args, msa_used)`` for the MSA source in use.

    ``seq`` is one chain, or several joined with ``:`` (ColabFold's complex notation). ``choice`` is
    :func:`msa_choice`; ``msa_used`` is ``"local_database"``, ``"colabfold_server"`` or ``"single_sequence"``.
    """
    if choice == "none":
        path = os.path.join(work, "query.fasta")
        with open(path, "w") as fh:
            fh.write(f">query\n{seq}\n")
        return path, ["--msa-mode", "single_sequence"], "single_sequence"
    if choice == "colabfold":
        path = os.path.join(work, "query.fasta")
        with open(path, "w") as fh:
            fh.write(f">query\n{seq}\n")
        return path, ["--msa-mode", "mmseqs2_uniref_env"], "colabfold_server"
    if ":" in seq and MSA_URL:
        raise ValueError("Complex prediction with a local MSA database is not supported by this container yet. "
                         "Clear the database URL for this model, or enable the public ColabFold server option.")
    if MSA_URL:
        req = urllib.request.Request(MSA_URL + "/v1/msa", json.dumps({"sequence": seq}).encode(),
                                     {"content-type": "application/json"})
        with urllib.request.urlopen(req, timeout=3600) as resp:  # nosec B310 - URL is set by the Phonos admin
            a3m = json.load(resp).get("a3m")
        if not a3m:
            raise RuntimeError("The MSA service returned no alignment.")
        path = os.path.join(work, "query.a3m")
        with open(path, "w") as fh:
            fh.write(a3m)
        return path, [], "local_database"
    path = os.path.join(work, "query.fasta")
    with open(path, "w") as fh:
        fh.write(f">query\n{seq}\n")
    if PUBLIC_MSA:
        return path, ["--msa-mode", "mmseqs2_uniref_env"], "colabfold_server"
    return path, ["--msa-mode", "single_sequence"], "single_sequence"


def load():
    from colabfold.download import default_data_dir, download_alphafold_params

    download_alphafold_params(MODEL_TYPE, default_data_dir)


def _int_param(body, key, default, low, high):
    val = body.get(key)
    if val in (None, ""):
        return default
    try:
        return max(low, min(high, int(float(val))))
    except (TypeError, ValueError):
        return default


def _read_scores(out_dir):
    scores = []
    for path in sorted(glob.glob(os.path.join(out_dir, "*_scores_rank_*.json"))):
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
            plddt = data.get("plddt")
            entry = {"file": os.path.basename(path)}
            if isinstance(plddt, list) and plddt:
                entry["mean_plddt"] = round(sum(plddt) / len(plddt), 2)
            for k in ("ptm", "iptm", "max_pae"):
                if k in data and data[k] is not None:
                    entry[k] = round(float(data[k]), 4)
            scores.append(entry)
        except (OSError, ValueError, TypeError):
            continue
    return scores


def infer(body):
    chains = chains_of(body)
    seq = ":".join(chains)
    num_recycles = _int_param(body, "num_recycles", RECYCLES, 0, 12)
    num_models = _int_param(body, "num_models", MODELS, 1, 5)
    num_relax = _int_param(body, "num_relax", 0, 0, 5)
    choice = msa_choice(body)
    with tempfile.TemporaryDirectory() as work:
        path, extra, msa_used = plan(seq, work, choice)
        out = os.path.join(work, "out")
        cmd = ["colabfold_batch", path, out, "--model-type", MULTIMER_TYPE if len(chains) > 1 else MODEL_TYPE,
               "--num-models", str(num_models), "--num-recycle", str(num_recycles), "--num-relax", str(num_relax)] + extra
        run = subprocess.run(cmd, capture_output=True, text=True, timeout=7200, check=False)
        pdbs = sorted(glob.glob(os.path.join(out, "*_relaxed_rank_*.pdb"))) or \
            sorted(glob.glob(os.path.join(out, "*_unrelaxed_rank_*.pdb")))
        if run.returncode != 0 or not pdbs:
            raise RuntimeError((run.stderr or run.stdout or "ColabFold produced no structure").strip()[-400:])
        pdb_texts = []
        for p in pdbs:
            with open(p, encoding="utf-8") as fh:
                pdb_texts.append(fh.read())
        scores = _read_scores(out)
        resp = {"pdbs": pdb_texts, "msa_mode": msa_used,
                "model_type": MULTIMER_TYPE if len(chains) > 1 else MODEL_TYPE}
        if scores:
            resp["scores"] = scores
        return resp


app = create_app("AlphaFold2 (ColabFold)", "/biology/deepmind/alphafold2", load, infer)
