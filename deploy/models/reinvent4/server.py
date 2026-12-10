"""REINVENT 4 (MolecularAI/REINVENT4, Apache-2.0) — generative small-molecule design server.

POST /biology/astrazeneca/reinvent4/generate
  {
    "mode": "de_novo" | "mol2mol" | "libinvent" | "linkinvent",
    "smiles": "",                    # required for mol2mol, libinvent ([*]), linkinvent (w1|w2)
    "num_molecules": 20,             # 1..200 per input seed (or total for de_novo)
    "sample_strategy": "multinomial",# multinomial | beamsearch (mol2mol only)
    "temperature": 1.0,              # 0.1..2.5 (multinomial)
    "unique_molecules": true,
    "randomize_smiles": true,
    "seed": 42
  }
->
  {
    "model": "reinvent4",
    "mode": "...",
    "prior": "...",
    "count": N,
    "smiles_list": [...],
    "molecules": [{"smiles": "...", "nll": ..., "mw": ..., "logp": ..., "qed": ..., "tpsa": ...}]
  }
"""
import csv
import json
import math
import os
import subprocess
import tempfile
import urllib.request

from phonos_server import DEVICE, create_app

CACHE_DIR = os.environ.get("PHONOS_REINVENT4_CACHE", "/cache/priors")
ZENODO_BASE = "https://zenodo.org/api/records/20701824/files"
MIN_PRIOR_BYTES = 1_000_000
MAX_SEEDS = 16
MAX_SMILES_LEN = 512
_ALLOWED_SMILES = set("ABCDEFGHIKLMNOPRSTUVWXYZabcdefghiklmnoprstuvy0123456789@+-[]()=#$%/\\.:*~|")

PRIORS = {
    "de_novo": "reinvent_pubchem.prior",
    "mol2mol": "pubchem_ecfp4_with_count_with_rank_reinvent4_dict_voc.prior",
    "libinvent": "libinvent.prior",
    "linkinvent": "linkinvent.prior",
}
NEEDS_SEEDS = {"mol2mol", "libinvent", "linkinvent"}
STRATEGIES = {"multinomial", "beamsearch"}


def ensure_prior(mode):
    filename = PRIORS[mode]
    os.makedirs(CACHE_DIR, exist_ok=True)
    target = os.path.join(CACHE_DIR, filename)
    if os.path.isfile(target) and os.path.getsize(target) >= MIN_PRIOR_BYTES:
        return target
    url = f"{ZENODO_BASE}/{filename}/content"
    part = target + ".part"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Phonos-REINVENT4/1.0"})
        with urllib.request.urlopen(req, timeout=300) as resp, open(part, "wb") as out:
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
        if os.path.getsize(part) < MIN_PRIOR_BYTES:
            raise RuntimeError(f"Download from {url} did not return a valid REINVENT 4 prior.")
        os.replace(part, target)
        return target
    except Exception:
        try:
            if os.path.exists(part):
                os.unlink(part)
        except OSError:
            pass
        raise


def load():
    # Pre-fetch the compact de novo prior (~23.5 MB) at startup; heavier priors fetch on first use.
    ensure_prior("de_novo")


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


def _as_float(value, default, lo, hi, name):
    if value is None or value == "":
        return default
    try:
        n = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"'{name}' must be a number.") from None
    if not math.isfinite(n) or not lo <= n <= hi:
        raise ValueError(f"'{name}' must be between {lo} and {hi}.")
    return n


def _parse_seeds(raw, mode):
    if raw is None:
        return []
    if isinstance(raw, list):
        lines = [str(x or "").strip() for x in raw]
    else:
        lines = [ln.strip() for ln in str(raw).splitlines()]

    seeds = []
    for ln in lines:
        if not ln or ln.startswith("#"):
            continue
        smi = ln.split()[0].strip()
        if not smi or set(smi) - _ALLOWED_SMILES or len(smi) > MAX_SMILES_LEN:
            raise ValueError(f"Invalid seed SMILES: {smi!r}.")
        if mode == "libinvent" and "*" not in smi:
            raise ValueError(f"LibInvent scaffold {smi!r} must include attachment points using '*' (e.g. '[*:0]c1ccc([*:1])cc1').")
        if mode == "linkinvent" and ("|" not in smi or "*" not in smi):
            raise ValueError(f"LinkInvent warheads {smi!r} must be two fragments separated by '|' with '*' attachment points.")
        seeds.append(smi)

    if len(seeds) > MAX_SEEDS:
        raise ValueError(f"At most {MAX_SEEDS} seed molecules per request.")
    return seeds


def parse(body):
    if not isinstance(body, dict):
        raise ValueError("Request body must be a JSON object.")

    mode = str(body.get("mode") or "de_novo").strip().lower()
    if mode not in PRIORS:
        raise ValueError(f"Unknown mode {mode!r}; choose one of {', '.join(PRIORS)}.")

    seeds = _parse_seeds(body.get("smiles") or body.get("smiles_list"), mode)
    if mode in NEEDS_SEEDS and not seeds:
        raise ValueError(f"Mode {mode!r} requires at least one seed in 'smiles'.")

    num_molecules = _as_int(body.get("num_molecules"), 20, 1, 200, "num_molecules")
    strategy = str(body.get("sample_strategy") or "multinomial").strip().lower()
    if strategy not in STRATEGIES:
        raise ValueError(f"Unknown 'sample_strategy' {strategy!r}; choose 'multinomial' or 'beamsearch'.")
    if strategy == "beamsearch" and mode != "mol2mol":
        raise ValueError("'beamsearch' sampling is only supported for 'mol2mol' mode.")

    temperature = _as_float(body.get("temperature"), 1.0, 0.1, 2.5, "temperature")
    unique = _as_bool(body.get("unique_molecules"), True)
    randomize = _as_bool(body.get("randomize_smiles"), True)
    seed_raw = body.get("seed")
    seed = None if seed_raw in (None, "") else _as_int(seed_raw, 42, 0, 999999, "seed")

    return {
        "mode": mode,
        "seeds": seeds,
        "num_molecules": num_molecules,
        "sample_strategy": strategy,
        "temperature": temperature,
        "unique_molecules": unique,
        "randomize_smiles": randomize,
        "seed": seed,
    }


def _rdkit_props(smi):
    try:
        from rdkit import Chem
        from rdkit.Chem import Descriptors, QED, rdMolDescriptors
    except ImportError:
        return {}
    mol = Chem.MolFromSmiles(smi)
    if mol is None:
        return {}
    return {
        "mw": round(float(Descriptors.MolWt(mol)), 2),
        "logp": round(float(Descriptors.MolLogP(mol)), 3),
        "qed": round(float(QED.qed(mol)), 4),
        "tpsa": round(float(rdMolDescriptors.CalcTPSA(mol)), 2),
    }


def _safe_float(val):
    try:
        f = float(val)
        return round(f, 4) if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def parse_output_csv(csv_text):
    rows = []
    reader = csv.DictReader(csv_text.splitlines())
    for raw in reader:
        smi = (raw.get("SMILES") or "").strip()
        if not smi:
            continue
        state = str(raw.get("SMILES_state") or "1").strip()
        # REINVENT4 SmilesState: 0 = invalid, 1 = valid, 2 = duplicate
        if state == "0":
            continue
        rec = {"smiles": smi}
        nll = _safe_float(raw.get("NLL"))
        if nll is not None:
            rec["nll"] = nll
        if raw.get("Input_SMILES"):
            rec["input_smiles"] = raw["Input_SMILES"].strip()
        if raw.get("Tanimoto"):
            tan = _safe_float(raw.get("Tanimoto"))
            if tan is not None:
                rec["tanimoto"] = tan
        if raw.get("Scaffold"):
            rec["scaffold"] = raw["Scaffold"].strip()
        if raw.get("R-groups"):
            rec["r_groups"] = raw["R-groups"].strip()
        if raw.get("Warheads"):
            rec["warheads"] = raw["Warheads"].strip()
        if raw.get("Linker"):
            rec["linker"] = raw["Linker"].strip()
        rec.update(_rdkit_props(smi))
        rows.append(rec)
    rows.sort(key=lambda r: (r.get("nll") is None, r.get("nll", 0.0)))
    return rows


def build_config(spec, prior_path, out_csv, smiles_path=None):
    params = {
        "model_file": prior_path,
        "output_file": out_csv,
        "num_smiles": spec["num_molecules"],
        "unique_molecules": spec["unique_molecules"],
        "randomize_smiles": spec["randomize_smiles"],
    }
    if smiles_path:
        params["smiles_file"] = smiles_path
    if spec["mode"] == "mol2mol":
        params["sample_strategy"] = spec["sample_strategy"]
        if spec["sample_strategy"] == "multinomial":
            params["temperature"] = spec["temperature"]
    return {
        "run_type": "sampling",
        "device": "cuda:0" if DEVICE == "cuda" else "cpu",
        "parameters": params,
    }


def infer(body):
    spec = parse(body)
    prior_path = ensure_prior(spec["mode"])

    with tempfile.TemporaryDirectory(prefix="phonos_r4_") as work:
        smiles_path = None
        if spec["seeds"]:
            smiles_path = os.path.join(work, "seeds.smi")
            with open(smiles_path, "w", encoding="utf-8") as fh:
                fh.write("\n".join(spec["seeds"]) + "\n")

        out_csv = os.path.join(work, "sampling.csv")
        cfg_path = os.path.join(work, "config.json")
        cfg = build_config(spec, prior_path, out_csv, smiles_path)
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh)

        cmd = ["reinvent", "-f", "json", "-d", "cuda" if DEVICE == "cuda" else "cpu"]
        if spec["seed"] is not None:
            cmd += ["-s", str(spec["seed"])]
        cmd.append(cfg_path)

        proc = subprocess.run(cmd, cwd=work, capture_output=True, text=True, timeout=600, check=False)
        if proc.returncode != 0 or not os.path.isfile(out_csv):
            tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-8:]
            raise RuntimeError("REINVENT 4 failed: " + " | ".join(tail)[:400])

        with open(out_csv, encoding="utf-8", errors="replace") as fh:
            molecules = parse_output_csv(fh.read())

    if not molecules:
        raise RuntimeError("REINVENT 4 did not generate any valid molecules for the given input.")

    return {
        "model": "reinvent4",
        "mode": spec["mode"],
        "prior": PRIORS[spec["mode"]],
        "count": len(molecules),
        "smiles_list": [m["smiles"] for m in molecules],
        "molecules": molecules,
    }


app = create_app("REINVENT 4", "/biology/astrazeneca/reinvent4/generate", load, infer)
