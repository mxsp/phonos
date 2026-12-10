"""BioEmu-2 (microsoft/bioemu2, MIT) — all-atom biomolecular conformational ensembles & folding.

POST /biology/microsoft/bioemu2/sample
  {
    "sequence": "NLYIQWLKDGGPSSGRPPPS",       # protein sequence (':' separates additional protein chains)
    "additional_chains": "",                  # optional lines: 'protein:SEQ', 'dna:ACGT', or 'rna:AUGC'
    "ligand_smiles": "",                      # optional ligand SMILES (comma or newline separated)
    "ligand_ccd": "",                         # optional PDB CCD codes (e.g. 'ATP, MG')
    "mode": "equilibrium",                    # equilibrium | structure
    "num_samples": 8,                         # 1..64 conformations
    "num_steps": 50,                          # 10..200 denoising steps
    "sampler": "edm",                         # edm | edm_gd | edm_fk | edm_fkc
    "physicality_filter": "high_quality",     # high_quality | high_quality_per_residue | no_violations | no_filter
    "a3m_file": "",                           # optional custom A3M alignment text (overrides MSA lookup)
    "seed": 42                                # optional RNG seed
  }
->
  {
    "model": "bioemu2",
    "checkpoint": "bioemu2-preview",
    "mode": "equilibrium",
    "msa_mode": "single_sequence" | "local_msa_db" | "colabfold_server" | "custom_a3m",
    "num_samples": N,
    "num_passed": K,
    "physicality": [{"frame": 0, "status": "passed", "reason": null}, ...],
    "ensemble_stats": {"mean_pairwise_ca_rmsd_angstrom": ..., "max_pairwise_ca_rmsd_angstrom": ...},
    "pdbs": ["MODEL        1\nATOM ... ENDMDL\n..."]
  }
"""
import json
import os
import re
import tempfile
import urllib.request

from phonos_server import DEVICE, create_app

CHECKPOINT = os.environ.get("PHONOS_BIOEMU2_CHECKPOINT", "bioemu2-preview")
PRECISION = os.environ.get("PHONOS_BIOEMU2_PRECISION", "bf16-mixed")
MSA_URL = os.environ.get("PHONOS_MSA_URL", "").strip().rstrip("/")
USE_MSA_SERVER = os.environ.get("PHONOS_BIOEMU2_MSA_SERVER", "0").strip().lower() in ("1", "true", "yes", "on")

MAX_TOTAL_RESIDUES = 3000
MAX_CHAINS = 12
MAX_LIGANDS = 8
MAX_SMILES_LEN = 512

_PROTEIN_AA = set("ACDEFGHIKLMNPQRSTVWYX")
_DNA_NT = set("ACGTN")
_RNA_NT = set("ACGUN")
_ALLOWED_SMILES = set("ABCDEFGHIKLMNOPRSTUVWXYZabcdefghiklmnoprstuvy0123456789@+-[]()=#$%/\\.:*~")
_CCD_RE = re.compile(r"^[A-Z0-9]{1,5}$")

MODES = {"equilibrium", "structure"}
SAMPLERS = {"edm", "edm_gd", "edm_fk", "edm_fkc"}
PHYSICALITY_MODES = {"high_quality", "high_quality_per_residue", "no_violations", "no_filter"}

STATE = {"model": None}


def _enable_trimul_fallback():
    """Use BioEmu-2's built-in PyTorch TriangleMultiplicationFull on CPU or when cuEquivariance is absent."""
    from bioemu2.biomoa.ops import triangle_multiplication as tm

    for cls_name in ("TriangleMultiplicationCueq", "TriangleMultiplicationCueqTiled"):
        cls = getattr(tm, cls_name, None)
        if cls is None or getattr(cls, "_phonos_fallback_wrapped", False):
            continue
        orig_forward = cls.forward

        def _make_forward(orig):
            def _forward(self, x, mask):
                if not getattr(tm, "HAS_CUEQ", False) or not x.is_cuda:
                    return tm.TriangleMultiplicationFull.forward(self, x, mask)
                return orig(self, x, mask)
            return _forward

        cls.forward = _make_forward(orig_forward)
        cls._phonos_fallback_wrapped = True


def load():
    import torch
    from bioemu2 import load_model

    _enable_trimul_fallback()
    if DEVICE != "cuda":
        torch.set_num_threads(max(1, os.cpu_count() or 1))
    device = "cuda" if (DEVICE == "cuda" and torch.cuda.is_available()) else "cpu"
    if device == "cuda":
        precision = PRECISION
        if precision == "bf16-mixed" and not torch.cuda.is_bf16_supported():
            precision = "32-true"
    else:
        precision = "32-true"
    matmul_precision = "high" if device == "cuda" else None
    STATE["model"] = load_model(
        checkpoint=CHECKPOINT,
        device=device,
        precision=precision,
        matmul_precision=matmul_precision,
    )


def _clean_seq(raw, alphabet, label):
    lines = [ln.strip() for ln in str(raw or "").splitlines() if ln.strip() and not ln.strip().startswith(">")]
    seq = "".join("".join(lines).split()).upper()
    if not seq or set(seq) - alphabet:
        raise ValueError(f"Invalid {label} sequence.")
    return seq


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


def parse(body):
    if not isinstance(body, dict):
        raise ValueError("Request body must be a JSON object.")

    proteins = []
    dna = []
    rna = []
    ligand_smiles = []
    ligand_ccd = []

    raw_seq = str(body.get("sequence") or "").strip()
    if raw_seq:
        # Strip FASTA headers first, then allow ':' to delimit multi-chain proteins.
        lines = [ln.strip() for ln in raw_seq.splitlines() if ln.strip() and not ln.strip().startswith(">")]
        joined = "".join(lines)
        for part in joined.split(":"):
            p = part.strip()
            if p:
                proteins.append(_clean_seq(p, _PROTEIN_AA, "protein"))

    raw_extra = body.get("additional_chains")
    if isinstance(raw_extra, list):
        extra_lines = [str(x or "").strip() for x in raw_extra]
    else:
        extra_lines = [ln.strip() for ln in str(raw_extra or "").splitlines()]

    for ln in extra_lines:
        if not ln or ln.startswith("#"):
            continue
        if ":" in ln:
            kind, seq_part = ln.split(":", 1)
            kind = kind.strip().lower()
        else:
            kind, seq_part = "protein", ln
        if kind == "protein":
            proteins.append(_clean_seq(seq_part, _PROTEIN_AA, "protein"))
        elif kind == "dna":
            dna.append(_clean_seq(seq_part, _DNA_NT, "DNA"))
        elif kind == "rna":
            rna.append(_clean_seq(seq_part, _RNA_NT, "RNA"))
        else:
            raise ValueError(f"Unknown chain type {kind!r} in 'additional_chains'; use protein:, dna:, or rna:.")

    raw_lig = body.get("ligand_smiles")
    if isinstance(raw_lig, list):
        lig_tokens = [str(x or "").strip() for x in raw_lig]
    else:
        lig_tokens = [t.strip() for t in re.split(r"[\n,]+", str(raw_lig or ""))]
    for smi in lig_tokens:
        if not smi:
            continue
        if set(smi) - _ALLOWED_SMILES or len(smi) > MAX_SMILES_LEN:
            raise ValueError(f"Invalid ligand SMILES: {smi!r}.")
        ligand_smiles.append(smi)

    raw_ccd = body.get("ligand_ccd")
    if isinstance(raw_ccd, list):
        ccd_tokens = [str(x or "").strip().upper() for x in raw_ccd]
    else:
        ccd_tokens = [t.strip().upper() for t in re.split(r"[\s,;]+", str(raw_ccd or ""))]
    for code in ccd_tokens:
        if not code:
            continue
        if not _CCD_RE.match(code):
            raise ValueError(f"Invalid ligand CCD code {code!r} (expected 1-5 alphanumeric characters, e.g. ATP).")
        ligand_ccd.append(code)

    total_chains = len(proteins) + len(dna) + len(rna)
    if total_chains == 0:
        raise ValueError("Provide at least one polymer sequence via 'sequence' or 'additional_chains'.")
    if total_chains > MAX_CHAINS:
        raise ValueError(f"At most {MAX_CHAINS} polymer chains per request.")
    total_len = sum(len(s) for s in proteins + dna + rna)
    if total_len > MAX_TOTAL_RESIDUES:
        raise ValueError(f"Total polymer length {total_len} exceeds limit ({MAX_TOTAL_RESIDUES} residues).")
    if len(ligand_smiles) + len(ligand_ccd) > MAX_LIGANDS:
        raise ValueError(f"At most {MAX_LIGANDS} ligands per request.")

    mode = str(body.get("mode") or "equilibrium").strip().lower()
    if mode not in MODES:
        raise ValueError(f"Unknown mode {mode!r}; choose 'equilibrium' or 'structure'.")

    num_samples = _as_int(body.get("num_samples"), 8, 1, 64, "num_samples")
    num_steps_raw = body.get("num_steps")
    num_steps = None if num_steps_raw in (None, "") else _as_int(num_steps_raw, 50, 10, 200, "num_steps")

    sampler = str(body.get("sampler") or "edm").strip().lower()
    if sampler not in SAMPLERS:
        raise ValueError(f"Unknown sampler {sampler!r}; choose one of {', '.join(sorted(SAMPLERS))}.")

    phys = str(body.get("physicality_filter") or "high_quality").strip().lower()
    if phys not in PHYSICALITY_MODES:
        raise ValueError(
            f"Unknown physicality_filter {phys!r}; choose one of {', '.join(sorted(PHYSICALITY_MODES))}."
        )

    a3m_text = str(body.get("a3m_file") or "").strip()
    if a3m_text:
        if not a3m_text.startswith(">"):
            raise ValueError("'a3m_file' must be a valid A3M alignment starting with '>'.")
        if len(set(proteins)) > 1:
            raise ValueError("A single 'a3m_file' applies only to a single unique protein sequence (monomer/homomer).")

    seed_raw = body.get("seed")
    seed = None if seed_raw in (None, "") else _as_int(seed_raw, 42, 0, 999999, "seed")

    return {
        "proteins": proteins,
        "dna": dna,
        "rna": rna,
        "ligand_smiles": ligand_smiles,
        "ligand_ccd": ligand_ccd,
        "mode": mode,
        "num_samples": num_samples,
        "num_steps": num_steps,
        "sampler": sampler,
        "physicality_filter": phys,
        "a3m_file": a3m_text,
        "seed": seed,
    }


def _fetch_local_a3m(sequence):
    req = urllib.request.Request(
        f"{MSA_URL}/v1/msa",
        data=json.dumps({"sequence": sequence}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=300) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    a3m = str(data.get("a3m") or "").strip()
    if not a3m or not a3m.startswith(">"):
        raise RuntimeError("Local MSA service did not return a valid A3M alignment.")
    return a3m + "\n"


def _protein_chains_of(system):
    """Return [(chain_id, sequence), ...] for all protein chains in a BioEmu2 System."""
    out = []
    for ent in getattr(system, "entities", ()):
        etype = str(getattr(ent, "entity_type", "")).lower()
        if etype == "protein" or type(ent).__name__ == "Protein":
            seq = ent.sequence
            for cid in ent.asym_ids:
                out.append((cid, seq))
    return out


def resolve_msa(system, a3m_text):
    """Build BioEmu2 MSA without sending sequences to external servers unless explicitly enabled."""
    from bioemu2 import MSA

    prot_chains = _protein_chains_of(system)
    if not prot_chains:
        return None, "none"

    if a3m_text:
        text = a3m_text if a3m_text.endswith("\n") else a3m_text + "\n"
        return MSA({cid: text for cid, _ in prot_chains}), "custom_a3m"

    if MSA_URL:
        cache = {}
        mapping = {}
        for cid, seq in prot_chains:
            if seq not in cache:
                cache[seq] = _fetch_local_a3m(seq)
            mapping[cid] = cache[seq]
        return MSA(mapping), "local_msa_db"

    if USE_MSA_SERVER:
        return None, "colabfold_server"

    # Privacy-preserving default: single-sequence A3M keeps all sequences local.
    return MSA({cid: f">query_{cid}\n{seq}\n" for cid, seq in prot_chains}), "single_sequence"


def _ensemble_stats(traj):
    import mdtraj

    stats = {
        "num_frames": int(len(traj)),
        "num_atoms": int(traj.n_atoms),
        "num_residues": int(traj.n_residues),
    }
    ca_idx = traj.topology.select("name CA")
    if len(ca_idx) >= 3 and len(traj) >= 2:
        ca_traj = traj.atom_slice(ca_idx)
        dists = []
        for i in range(len(ca_traj) - 1):
            # mdtraj.rmsd returns nanometers -> convert to Angstroms.
            rmsd_ang = mdtraj.rmsd(ca_traj[i + 1:], ca_traj, i) * 10.0
            dists.extend(float(v) for v in rmsd_ang)
        if dists:
            stats["mean_pairwise_ca_rmsd_angstrom"] = round(sum(dists) / len(dists), 3)
            stats["max_pairwise_ca_rmsd_angstrom"] = round(max(dists), 3)
    return stats


def infer(body):
    from bioemu2 import EmuSession, System, check_physicality
    from bioemu2.sampling import sampler_from_preset

    spec = parse(body)
    model = STATE["model"]
    if model is None:
        raise RuntimeError("BioEmu-2 model is not loaded.")

    system = System.from_description(
        proteins=spec["proteins"] or None,
        dna=spec["dna"] or None,
        rna=spec["rna"] or None,
        ligand_smiles=spec["ligand_smiles"] or None,
        ligand_ccd_codes=spec["ligand_ccd"] or None,
    )
    msa, msa_mode = resolve_msa(system, spec["a3m_file"])
    configured_sampler = sampler_from_preset(
        spec["sampler"], mode=spec["mode"], num_steps=spec["num_steps"]
    )
    session = EmuSession(system, model=model, mode=spec["mode"], msa=msa)
    samples = session.sample(
        num_samples=spec["num_samples"],
        sampler=configured_sampler,
        seed=spec["seed"],
        progress=False,
    )

    report = check_physicality(samples, mode=spec["physicality_filter"], system=system)
    phys_rows = []
    for idx, (ok, reason) in enumerate(zip(report.passed, report.reasons)):
        status = "not_checked" if not report.checked else ("passed" if bool(ok) else "rejected")
        phys_rows.append({"frame": idx, "status": status, "reason": reason})

    passing_idx = [i for i, ok in enumerate(report.passed) if bool(ok)]
    all_failed = bool(report.checked and not passing_idx)
    selected = samples[passing_idx] if passing_idx else samples

    with tempfile.NamedTemporaryFile(suffix=".pdb", delete=False) as fh:
        pdb_path = fh.name
    try:
        selected.save_pdb(pdb_path)
        with open(pdb_path, encoding="utf-8", errors="replace") as fh:
            pdb_text = fh.read()
    finally:
        try:
            os.unlink(pdb_path)
        except OSError:
            pass

    return {
        "model": "bioemu2",
        "checkpoint": CHECKPOINT,
        "mode": spec["mode"],
        "msa_mode": msa_mode,
        "sampler": spec["sampler"],
        "physicality_filter": spec["physicality_filter"],
        "num_samples": int(len(samples)),
        "num_passed": len(passing_idx),
        "all_frames_failed_physicality": all_failed,
        "physicality": phys_rows,
        "ensemble_stats": _ensemble_stats(selected),
        "pdbs": [pdb_text],
    }


app = create_app("BioEmu-2", "/biology/microsoft/bioemu2/sample", load, infer)
