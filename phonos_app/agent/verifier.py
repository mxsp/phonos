"""Deterministic programmatic scientific verifier for Phonos Pandora.

Runs in milliseconds with zero LLM tokens before (and alongside) the
backpropagation judge (``hindsight.py``) and on Team Lead deliverables.

Checks performed:
1. **Identifier & citation provenance**: every explicit ``PMID``, ``DOI``,
   ``PDB``, ``UniProt``, ``ChEMBL``, ``PubChem CID``, ``NCT``, ``job_id``,
   ``art_...`` and library passage ``[P<id>:<n>]`` quoted in an answer must
   appear in the session's tool traces, user request, or project database.
2. **Chemistry SMILES validity (RDKit when available)**: checks explicitly
   labeled SMILES strings for syntax/valence errors and PAINS alerts.
3. **Mutation wild-type residue index audit**: when a protein sequence was
   fetched during the turn, verifies that cited point mutations (e.g. ``G12D``,
   ``R248W``) match the actual wild-type residue at that 1-based position.
4. **Job status reconciliation**: cross-checks cited ``job_...`` IDs against
   ``job_logs`` so failed or still-running jobs are never reported as finished
   successes.
5. **Epistemic overclaim & control calibration checks**: flags wet-lab
   certainty phrasing unsupported by literature/experiment and notes missing
   positive/negative calibration controls in active modeling ledgers.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from .db import as_dicts
from .tools import ToolContext, ToolSpec

# Patterns that unambiguously name scientific identifiers in prose/tables.
_ID_PATTERNS: tuple[tuple[str, re.Pattern], ...] = (
    ("PMID", re.compile(r"\bPMID[:\s#]*(\d{5,10})\b", re.IGNORECASE)),
    ("DOI", re.compile(r"\b(10\.\d{4,9}/[^\s,;)\]>\"'`]+)", re.IGNORECASE)),
    ("PDB", re.compile(r"\bPDB(?:\s+ID|\s+code)?[:\s#]+([0-9][A-Za-z0-9]{3})\b", re.IGNORECASE)),
    ("UniProt", re.compile(r"\bUniProt(?:\s+ID|\s+accession)?[:\s#]+([A-NR-Z][0-9][A-Z0-9]{3}[0-9](?:[A-Z0-9]{3}[0-9])?)\b", re.IGNORECASE)),
    ("ChEMBL", re.compile(r"\b(CHEMBL\d{2,10})\b", re.IGNORECASE)),
    ("NCT", re.compile(r"\b(NCT\d{6,10})\b", re.IGNORECASE)),
    ("CID", re.compile(r"\b(?:PubChem\s+)?CID[:\s#]*(\d{2,12})\b", re.IGNORECASE)),
    ("Job", re.compile(r"\b(job_[A-Za-z0-9_-]{4,64})\b")),
    ("Artifact", re.compile(r"\b(art_[a-f0-9]{6,24})\b")),
    ("Library", re.compile(r"\[(P\d+:\d+)\]")),
)

# Explicit SMILES declarations (avoid grabbing arbitrary prose words).
_SMILES_RE = re.compile(
    r"(?:SMILES|smiles)\s*[:=]\s*`?([A-Za-z0-9@+\-\[\]\(\)\\/#%=.$]{6,220})`?",
)

# Protein point mutations like R248W, G12D, p.Thr790Met -> 1-letter form.
_AA = "ACDEFGHIKLMNPQRSTVWY"
_MUTATION_RE = re.compile(rf"\b([{_AA}])(\d{{1,5}})([{_AA}])\b")
_SEQ_JSON_RE = re.compile(r'"(?:sequence|seq|aa_sequence|protein_sequence)"\s*:\s*"([ACDEFGHIKLMNPQRSTVWY]{25,5000})"')
_FASTA_SEQ_RE = re.compile(r"(?:^|\n)([ACDEFGHIKLMNPQRSTVWY]{30,5000})(?:\n|$)")

_OVERCLAIM_RE = re.compile(
    r"\b(?:proves?\s+(?:strong\s+)?binding|experimentally\s+confirmed|clinically\s+proven|"
    r"definitively\s+(?:binds|stabilizes|pathogenic|cures)|100%\s+certain\s+to\s+bind)\b",
    re.IGNORECASE,
)
_CLAIM_JOB_OK_RE = re.compile(
    r"\b(?:succeeded|completed\s+successfully|finished\s+successfully|passed|optimal\s+pose|scored)\b",
    re.IGNORECASE,
)


def _norm_id(kind: str, raw: str) -> str:
    val = str(raw or "").strip().rstrip(".,;:)]}>")
    if kind == "DOI":
        return val.lower()
    if kind in ("PDB", "UniProt", "ChEMBL", "NCT"):
        return val.upper()
    if kind == "Library":
        return val.upper()
    return val


def extract_identifiers(text: str) -> dict[str, set[str]]:
    """Extract typed scientific identifiers explicitly mentioned in ``text``."""
    found: dict[str, set[str]] = {}
    body = str(text or "")
    for kind, pattern in _ID_PATTERNS:
        hits = {_norm_id(kind, m.group(1)) for m in pattern.finditer(body) if m.group(1)}
        if hits:
            found[kind] = hits
    return found


def _corpus_contains(corpus_low: str, corpus_raw: str, kind: str, ident: str) -> bool:
    if not ident:
        return True
    # Match the entire identifier. A different chunk of the same paper, a
    # longer numeric ID or a shared prefix is not evidence for the citation.
    case_sensitive = kind in ("Job", "Artifact")
    needle = ident if case_sensitive else ident.lower()
    haystack = corpus_raw if case_sensitive else corpus_low
    boundary = r"[a-zA-Z0-9_-]" if case_sensitive else r"[a-z0-9_]"
    if kind == "DOI":
        return bool(re.search(r"(?<![0-9])" + re.escape(needle) + r"(?=$|[\s,;)\]>\"'`]|[.](?:\s|$))", haystack))
    return bool(re.search(f"(?<!{boundary})" + re.escape(needle) + f"(?!{boundary})", haystack))


def _extract_sequences(corpus: str) -> list[str]:
    seqs: list[str] = []
    seen: set[str] = set()
    for pat in (_SEQ_JSON_RE, _FASTA_SEQ_RE):
        for m in pat.finditer(corpus):
            s = m.group(1).strip()
            if len(s) >= 25 and s not in seen:
                seen.add(s)
                seqs.append(s)
            if len(seqs) >= 12:
                return seqs
    return seqs


def _check_smiles(answer: str) -> tuple[list[str], list[str]]:
    """Validate explicitly labeled SMILES with RDKit if installed."""
    candidates = list(dict.fromkeys(m.group(1).strip() for m in _SMILES_RE.finditer(answer or "")))[:20]
    if not candidates:
        return [], []
    try:
        from rdkit import Chem
        from rdkit.Chem import FilterCatalog
    except Exception:  # noqa: BLE001 - RDKit optional in minimal test envs
        return [], []

    errors: list[str] = []
    warnings: list[str] = []
    pains_params = FilterCatalog.FilterCatalogParams()
    pains_params.AddCatalog(FilterCatalog.FilterCatalogParams.FilterCatalogs.PAINS)
    pains_cat = FilterCatalog.FilterCatalog(pains_params)

    for smi in candidates:
        mol = Chem.MolFromSmiles(smi)
        if mol is None:
            errors.append(f"Invalid SMILES syntax/valence in answer: `{smi[:80]}` (RDKit could not parse).")
            continue
        if pains_cat.HasMatch(mol) and "pains" not in (answer or "").lower():
            warnings.append(f"SMILES `{smi[:60]}` triggers an RDKit PAINS structural alert not disclosed in the answer.")
    return errors, warnings


def _check_mutations(answer: str, corpus: str) -> tuple[list[str], list[str]]:
    """Verify cited point mutations (e.g. G12D, R248W) against sequences fetched in the session."""
    seqs = _extract_sequences(corpus)
    if not seqs:
        return [], []
    # Filter obvious non-mutation tokens (like H1N1, T4L, A1A where wt==mut, or PDB IDs like 1A2B)
    muts = []
    seen: set[str] = set()
    for m in _MUTATION_RE.finditer(answer or ""):
        wt, pos_s, alt = m.group(1), m.group(2), m.group(3)
        pos = int(pos_s)
        token = f"{wt}{pos}{alt}"
        if wt == alt or pos < 1 or pos > 4000 or token in seen:
            continue
        # Ignore common acronyms (e.g. A1C, G1P, T1D, P2Y, S1P, C1Q)
        if pos <= 3 and token in {"A1C", "T1D", "T2D", "G1P", "S1P", "C1Q", "P2Y", "P2X", "M1G", "N1H"}:
            continue
        seen.add(token)
        muts.append((token, wt, pos))
    if not muts:
        return [], []

    verified: list[str] = []
    warnings: list[str] = []
    for token, wt, pos in muts[:20]:
        in_range = [s for s in seqs if len(s) >= pos]
        if not in_range:
            continue
        if any(s[pos - 1] == wt for s in in_range):
            verified.append(token)
        else:
            actual = in_range[0][pos - 1]
            warnings.append(
                f"Mutation `{token}` expects wild-type `{wt}` at position {pos}, but the fetched sequence has "
                f"`{actual}` at 1-based index {pos} (check isoform/PDB numbering offset)."
            )
    return verified, warnings


def _check_jobs_in_db(db, answer: str, job_ids: set[str]) -> tuple[list[str], list[str]]:
    """Verify cited job IDs against Phonos ``jobs`` table (never raises)."""
    if db is None or not job_ids:
        return [], []
    critical: list[str] = []
    confirmed: list[str] = []
    try:
        jlist = sorted(job_ids)[:30]
        placeholders = ", ".join(["%s"] * len(jlist))
        rows = as_dicts(db.execute(
            f"SELECT job_id, model, status, message FROM jobs WHERE job_id IN ({placeholders})",
            tuple(jlist),
        ).fetchall())
        by_id = {str(r.get("job_id")): r for r in rows if r.get("job_id")}
    except Exception:  # noqa: BLE001
        return [], []

    ans_low = (answer or "").lower()
    for jid in jlist:
        row = by_id.get(jid)
        if row is None:
            continue
        status = str(row.get("status") or "").strip().lower()
        confirmed.append(f"{jid} ({status})")
        if status in ("failed", "error", "cancelled", "canceled"):
            # Inspect local sentence window around jid to see if answer falsely claims success
            idx = ans_low.find(jid.lower())
            window = (answer or "")[max(0, idx - 140): idx + 200] if idx >= 0 else ""
            if window and _CLAIM_JOB_OK_RE.search(window) and not re.search(r"\b(fail|error|crash|cancel)", window, re.I):
                critical.append(
                    f"Job `{jid}` has database status '{status}', but the answer appears to report it as succeeded."
                )
    return critical, confirmed


_SIM_ID_RE = re.compile(r"\b(sim_[A-Za-z0-9]{4,32})\b")
_SIM_OK_RE = re.compile(
    r"\b(?:completed|succeeded|finished\s+successfully|converged|equilibrated|passed|clash-free|protonated)\b",
    re.IGNORECASE,
)
_SIM_NEG_RE = re.compile(
    r"\b(?:fail(?:ed|ure)?|error|crash|cancel(?:led|ed)?|not\s+converged|unconverged|"
    r"did\s+not\s+converge|incomplete|uncompleted|not\s+completed|not\s+finished|"
    r"did\s+not\s+(?:complete|finish|run)|unsuccessful|prepared|running|timed?\s*out|unverified)\b",
    re.IGNORECASE,
)
_CONV_CLAIM_RE = re.compile(r"\b(?:converged|equilibrated|at equilibrium|stable plateau)\b", re.IGNORECASE)
_DOCK_FREE_ENERGY_RE = re.compile(
    r"\b(?:docking(?:\s+score|\s+energy)?|binding\s+(?:free\s+)?energy|predicted\s+affinity|ΔG|delta\s*G)\b"
    r"[^.\n]{0,70}?\b(?:is|of|=|:)?\s*(-?\d+(?:\.\d+)?)\s*(kcal/mol|kJ/mol)\b", re.IGNORECASE)
_DOCK_PROXY_RE = re.compile(r"\b(?:proxy|ranking|not\s+(?:a\s+)?(?:true|exact|experimental)|relative\s+ranking|"
                            r"not\s+free\s+energy)\b", re.IGNORECASE)


def _check_simulation_claims(answer: str, corpus: str) -> list[str]:
    """Deterministic checks for common simulation unit, physics and convergence mistakes."""
    text = str(answer or "")
    low = text.lower()
    corpus_low = str(corpus or "").lower()
    notes: list[str] = []

    # 1. Force-field / solvent incompatibility (e.g. CHARMM36 with OPC/SPC/E)
    if re.search(r"charmm36|charmm\s*36|\bcharmm\b", low):
        for m in re.finditer(r"charmm36|charmm\s*36|\bcharmm\b", low):
            window = low[max(0, m.start() - 80): m.end() + 100]
            if re.search(r"\b(?:opc|spc/e|spce)\b", window) and not re.search(
                    r"\b(?:not|incompatible|avoid|instead|rather|requires?\s+tip3p|use\s+tip3p|mismatch)\b", window):
                notes.append("CHARMM36 force field is paired with OPC/SPC/E water in the answer; CHARMM36 requires "
                             "TIP3P water (or use an AMBER14 force field).")
                break

    # 2. Timestep unit / stability errors
    for m in re.finditer(r"(?:timestep|time\s*step|dt)\s*(?:of|=|:|is)?\s*(\d+(?:\.\d+)?)\s*(fs|ps|ns)\b", low):
        value = float(m.group(1))
        unit = m.group(2)
        if unit in ("ps", "ns"):
            notes.append(f"MD timestep reported as {m.group(1)} {unit} appears to use the wrong unit "
                         f"(timesteps are normally in femtoseconds; {m.group(1)} {unit} is far too large).")
        elif value > 10:
            notes.append(f"MD timestep {value:g} fs is outside the stable range (<= 10 fs; typical 1-4 fs with "
                         "constraints). Check units (fs vs ps).")
        elif value > 4.0:
            notes.append(f"MD timestep {value:g} fs is large for all-atom MD; use 2 fs or add HBonds constraints.")

    # 3. Temperature / pressure unit errors
    for m in re.finditer(r"(?:temperature|temp|t)\s*(?:of|=|:|is)?\s*(-?\d+(?:\.\d+)?)\s*(?:°\s*c|deg(?:ree)?s?\s*c|celsius)\b", low):
        val = float(m.group(1))
        notes.append(f"Temperature reported as {m.group(1)} °C; MD/quantum simulations require kelvin "
                     f"({val + 273.15:.1f} K). Convert explicitly and state K.")
    for m in re.finditer(r"temperature\s*(?:of|=|:|is)?\s*(-?\d+(?:\.\d+)?)\s*(k|kelvin)\b", low):
        val = float(m.group(1))
        if val <= 0 or val > 1000:
            notes.append(f"Temperature {val:g} K is outside the valid simulation range (0 < T <= 1000 K).")
    for m in re.finditer(r"pressure\s*(?:of|=|:|is)?\s*(\d+(?:\.\d+)?)\s*(bar|pa|kpa|mpa)\b", low):
        notes.append(f"Pressure reported in {m.group(2)} ({m.group(1)}); OpenMM NPT expects atmospheres (1 bar = "
                     "0.9869 atm) — verify the unit conversion.")

    # 4. Convergence claimed from too few frames
    for m in re.finditer(r"\b(\d{1,4})\s*(?:frames|snapshots|models)\b", low):
        n = int(m.group(1))
        if n < 10:
            window = low[max(0, m.start() - 120): m.end() + 160]
            if _CONV_CLAIM_RE.search(window) and not _SIM_NEG_RE.search(window):
                notes.append(f"Trajectory with only {n} frame(s) is described as converged/equilibrated; < 10 frames "
                             "is too short to establish convergence (extend sampling and report tail RMSD drift/std).")
                break
    if re.search(r"\b(?:single|one)[- ]frame\s+trajectory\b", low) and not _SIM_NEG_RE.search(low):
        notes.append("A single-frame trajectory cannot establish dynamics or convergence.")

    # 5. Failed / unconverged SCF reported as success
    scf_failed = bool(re.search(r"scf\s+(?:not\s+converged|failed|did\s+not\s+converge)|\"scf_converged\"\s*:\s*false",
                                corpus_low))
    if scf_failed and re.search(r"\b(?:scf|self[- ]consistent)\b", low) and not _SIM_NEG_RE.search(low):
        notes.append("A prior simulation output reports failed/unconverged SCF, but the answer does not disclose the "
                     "failure; never report an unconverged SCF energy as a final result.")
    for m in re.finditer(r"\b(?:scf|self[- ]consistent)\b", low):
        window = low[max(0, m.start() - 60): m.end() + 120]
        if re.search(r"\b(?:converged|convergence)\b", window) and re.search(
                r"\b(?:not|never|did\s+not|failed|unconverged)\b", window) is None:
            # Only flag if corpus shows contradiction or answer overclaims chemical accuracy
            if re.search(r"\b(?:chemical accuracy|exact|benchmark|dft|ccsd)\b", window):
                notes.append("Semi-empirical xTB/GFN SCF convergence is described as high-level DFT/CCSD accuracy; "
                             "xTB is a semi-empirical method, not a chemical-accuracy benchmark.")
                break

    # 6. Docking score / binding-energy overclaim
    if re.search(r"\bdocking\b", low) and _DOCK_FREE_ENERGY_RE.search(text) and not _DOCK_PROXY_RE.search(low):
        notes.append("Docking scores/poses are reported like exact binding free energies (kcal/mol); docking scores "
                     "are ranking proxies, not experimental affinities or exact ΔG. Use FEP/MM-GBSA with controls "
                     "and uncertainty for free-energy claims.")

    # 7. Clash / protonation claims contradicting structure QC
    if re.search(r"\b(?:clash[- ]free|no clashes|clean structure|fully protonated|correct protonation)\b", low) \
            and not _SIM_NEG_RE.search(low):
        if re.search(r"steric clash|clashes detected|no hydrogens|missing hydrogens|hydrogens_present\"\s*:\s*false",
                     corpus_low):
            notes.append("Answer claims a clash-free/protonated structure, but structure QC output reported clashes "
                         "or missing hydrogens; disclose and fix the warnings before dynamics.")
    return notes


def _check_simulations_in_db(db, answer: str, sim_ids: set[str]) -> tuple[list[str], list[str]]:
    """Reconcile cited simulation IDs against phonos_agent_simulations and their metadata."""
    if db is None or not sim_ids:
        return [], []
    critical: list[str] = []
    warnings: list[str] = []
    try:
        from .db import ensure_schema

        ensure_schema(db)
        ids = sorted(sim_ids)[:30]
        placeholders = ", ".join(["%s"] * len(ids))
        rows = as_dicts(db.execute(
            f"SELECT simulation_id, engine, status, validation, metrics, error "
            f"FROM phonos_agent_simulations WHERE simulation_id IN ({placeholders})",
            tuple(ids),
        ).fetchall())
    except Exception:  # noqa: BLE001
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
        return [], []
    by_id = {str(r.get("simulation_id")): r for r in rows if r.get("simulation_id")}
    ans = str(answer or "")
    ans_low = ans.lower()
    for sid in ids:
        row = by_id.get(sid)
        if row is None:
            continue
        status = str(row.get("status") or "").strip().lower()
        idx = ans_low.find(sid.lower())
        window = ans[max(0, idx - 180): idx + 260] if idx >= 0 else ""
        wlow = window.lower()
        claims_ok = bool(_SIM_OK_RE.search(window)) and not _SIM_NEG_RE.search(window)
        if status in ("failed", "error", "cancelled", "canceled", "timed_out", "prepared", "running"):
            if claims_ok:
                critical.append(
                    f"Simulation `{sid}` has database status '{status}', but the answer appears to report it as "
                    "completed/successful/converged."
                )
            continue
        # Completed simulation: inspect metrics/validation for contradicting claims
        metrics = row.get("metrics")
        if isinstance(metrics, str):
            try:
                metrics = json.loads(metrics)
            except Exception:  # noqa: BLE001
                metrics = {}
        metrics = metrics if isinstance(metrics, dict) else {}
        validation = row.get("validation")
        if isinstance(validation, str):
            try:
                validation = json.loads(validation)
            except Exception:  # noqa: BLE001
                validation = {}
        validation = validation if isinstance(validation, dict) else {}
        if metrics.get("converged") is False and _CONV_CLAIM_RE.search(window or ans) and not _SIM_NEG_RE.search(window or ans):
            critical.append(
                f"Simulation `{sid}` metrics report converged=false, but the answer claims convergence/"
                "equilibration without disclosing the unconverged tail."
            )
        if metrics.get("scf_converged") is False and not _SIM_NEG_RE.search(window or ans):
            critical.append(f"Simulation `{sid}` records scf_converged=false (failed/unconverged SCF), but the "
                            "answer reports the result without disclosing failure.")
        n_frames = metrics.get("n_frames")
        if isinstance(n_frames, (int, float)) and 0 < int(n_frames) < 10 and _CONV_CLAIM_RE.search(window or ans) \
                and not _SIM_NEG_RE.search(window or ans):
            critical.append(f"Simulation `{sid}` has only {int(n_frames)} frame(s); claiming convergence/"
                            "equilibration from this trajectory is unsupported.")
        quality = validation.get("structure_quality") if isinstance(validation.get("structure_quality"), dict) else {}
        vwarn = " ".join(str(w) for w in (validation.get("warnings") or []))
        if (quality.get("clashes") or 0) > 0 and re.search(r"clash[- ]free|no clashes", wlow) \
                and not re.search(r"\b(?:not|failed|warning|clash(?:es)? detected)\b", wlow):
            warnings.append(f"Simulation `{sid}` structure QC detected {quality.get('clashes')} clash(es), but the "
                            "answer calls the structure clash-free.")
        if quality.get("hydrogens_present") is False and re.search(r"fully protonated|correct protonation", wlow) \
                and not re.search(r"\b(?:not|missing|warning|no hydrogens)\b", wlow):
            warnings.append(f"Simulation `{sid}` input structure had no hydrogens (missing protonation), but the "
                            "answer describes it as fully protonated.")
        if vwarn and re.search(r"no warnings|zero warnings|clean validation", ans_low) and not re.search(
                r"warnings?\s+(?:were|are)\s+(?:present|noted|disclosed)", ans_low):
            warnings.append(f"Simulation `{sid}` validation reported warnings, but the answer claims no warnings.")
    return critical, warnings


def _check_ledger_controls(db, scope_key: str) -> list[str]:
    if db is None or not scope_key:
        return []
    try:
        from . import campaign
        rows = campaign.ledger_list(db, scope_key, include_rejected=False, limit=100)
    except Exception:  # noqa: BLE001
        return []
    scored = [r for r in rows if r["status"] in ("active", "pareto", "promoted") and r.get("metrics")]
    if len(scored) < 3:
        return []
    has_pos = any(r["status"] == "control_pos" for r in rows)
    has_neg = any(r["status"] == "control_neg" for r in rows)
    notes: list[str] = []
    if not has_pos or not has_neg:
        missing = " and ".join(x for x, ok in (("positive control", has_pos), ("negative/decoy control", has_neg)) if not ok)
        notes.append(
            f"Candidate ledger has {len(scored)} scored candidates without a logged {missing} "
            "(consider logging calibration controls for scientific rigor)."
        )
    return notes


@dataclass
class VerificationReport:
    ok: bool
    critical_issues: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    verified_ids: list[str] = field(default_factory=list)
    ungrounded_ids: list[str] = field(default_factory=list)
    verified_mutations: list[str] = field(default_factory=list)
    score_penalty: int = 0

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "critical_issues": self.critical_issues[:10],
            "warnings": self.warnings[:10],
            "verified_ids": self.verified_ids[:25],
            "ungrounded_ids": self.ungrounded_ids[:15],
            "verified_mutations": self.verified_mutations[:15],
            "score_penalty": self.score_penalty,
            "summary": self.summary(),
        }

    def as_event(self) -> dict:
        return {
            "type": "verifier",
            "ok": self.ok,
            "critical_count": len(self.critical_issues),
            "warning_count": len(self.warnings),
            "verified_id_count": len(self.verified_ids),
            "ungrounded_ids": self.ungrounded_ids[:8],
            "critical_issues": self.critical_issues[:6],
            "warnings": self.warnings[:6],
            "summary": self.summary(),
        }

    def summary(self) -> str:
        if self.ok and not self.warnings:
            return f"Deterministic scientific audit passed ({len(self.verified_ids)} grounded ID(s))."
        if self.ok:
            return (f"Deterministic audit passed with {len(self.warnings)} advisory warning(s) "
                    f"({len(self.verified_ids)} grounded ID(s)).")
        return (f"Deterministic scientific audit flagged {len(self.critical_issues)} critical issue(s) "
                f"and {len(self.warnings)} warning(s).")

    def prompt_block(self) -> str:
        if not self.critical_issues and not self.warnings:
            if not self.verified_ids:
                return ""
            return (f"DETERMINISTIC PROGRAMMATIC AUDIT: PASSED "
                    f"({len(self.verified_ids)} identifier(s) verified in tool outputs: "
                    f"{', '.join(self.verified_ids[:12])}).\n")
        lines = ["DETERMINISTIC PROGRAMMATIC AUDIT (zero-LLM ground-truth checks):"]
        for item in self.critical_issues[:8]:
            lines.append(f"- [CRITICAL] {item}")
        for item in self.warnings[:6]:
            lines.append(f"- [WARNING] {item}")
        if self.verified_ids:
            lines.append(f"- Verified IDs present in tool traces: {', '.join(self.verified_ids[:12])}")
        return "\n".join(lines) + "\n"


def _outcome(msg: dict) -> dict:
    """Read execution state from a live result or its compacted stub."""
    try:
        payload = json.loads(msg.get("content") or "")
    except (ValueError, TypeError):
        return {}
    if isinstance(payload, dict) and payload.get("elided"):
        payload = payload.get("keys")
    return payload if isinstance(payload, dict) else {}


def _failed(facts: dict) -> bool:
    return bool(facts.get("ok") is False or facts.get("error_kind") or facts.get("timed_out")
                or facts.get("stopped") or facts.get("exit_code") not in (None, 0)
                or str(facts.get("status", "")).lower() in {"failed", "error", "cancelled", "canceled", "timed_out"})


def _build_corpus(messages: list[dict] | None, start_index: int = 0, extra_texts: list[str] | None = None) -> str:
    chunks: list[str] = []
    for msg in (messages or [])[max(0, start_index):]:
        role = msg.get("role")
        if role not in ("user", "tool"):
            continue
        content = msg.get("content")
        if isinstance(content, list):
            text = " ".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
        else:
            text = str(content or "")
        if role == "user" and text.startswith("[harness]"):
            continue  # Feedback can quote precisely the unsupported claim being challenged.
        if role == "tool" and (_failed(_outcome(msg)) or text.endswith("… (shortened to fit the context budget)")):
            continue
        if role == "tool" and (msg.get("_name") or msg.get("name")) in {"delegate_task", "delegate_parallel"}:
            # A helper draft, its task and the verifier's own warnings can all
            # mention unsupported citations. Only pass through observed handles.
            from .context_budget import helper_sources

            payload = _outcome(msg)
            chunks.extend(payload.get("helper_sources") or helper_sources(payload))
            continue
        if text:
            chunks.append(text)
    for extra in extra_texts or ():
        if extra:
            chunks.append(str(extra))
    return "\n".join(chunks)


def audit_answer(
    answer: str,
    *,
    corpus: str,
    db=None,
    scope_key: str = "",
    has_elided: bool = False,
    used_models_only: bool = False,
) -> VerificationReport:
    """Run all deterministic scientific checks on ``answer`` against ``corpus`` + optional DB."""
    text = str(answer or "")
    if not text.strip():
        return VerificationReport(ok=True)
    corpus_raw = str(corpus or "")
    corpus_low = corpus_raw.lower()

    critical: list[str] = []
    warnings: list[str] = []
    verified_ids: list[str] = []
    ungrounded_ids: list[str] = []

    extracted = extract_identifiers(text)
    for kind, idents in extracted.items():
        for ident in sorted(idents):
            label = f"{kind}:{ident}" if kind not in ("ChEMBL", "NCT", "Job", "Artifact", "Library") else ident
            if _corpus_contains(corpus_low, corpus_raw, kind, ident):
                verified_ids.append(label)
            else:
                ungrounded_ids.append(label)
                if has_elided and kind not in ("Job", "Artifact", "Library"):
                    warnings.append(
                        f"Identifier `{label}` did not appear in the un-elided tool trace (may be from an elided step — verify)."
                    )
                else:
                    critical.append(
                        f"Ungrounded identifier `{label}` cited in answer but absent from this session's tool outputs and request."
                    )

    # Check RDKit SMILES validity + PAINS
    smi_errs, smi_warns = _check_smiles(text)
    critical.extend(smi_errs)
    warnings.extend(smi_warns)

    # Check mutation WT residue indices against fetched sequences
    ver_muts, mut_warns = _check_mutations(text, corpus_raw)
    warnings.extend(mut_warns)

    # Check cited job IDs against DB job_logs
    job_crit, _job_conf = _check_jobs_in_db(db, text, extracted.get("Job", set()))
    critical.extend(job_crit)

    # Deterministic simulation unit/physics/convergence and simulation-record reconciliation checks
    warnings.extend(_check_simulation_claims(text, corpus_raw))
    sim_ids = {m.group(1) for m in _SIM_ID_RE.finditer(text)}
    sim_crit, sim_warns = _check_simulations_in_db(db, text, sim_ids)
    critical.extend(sim_crit)
    warnings.extend(sim_warns)

    # Check epistemic overclaim when no VERIFIED literature/experimental citation backs it
    has_lit_cite = any(v.startswith(("PMID:", "DOI:")) or re.match(r"^P\d+:\d+$", v) for v in verified_ids)
    if used_models_only and not has_lit_cite and _OVERCLAIM_RE.search(text):
        warnings.append(
            "Epistemic caution: answer uses experimental certainty language ('proves binding' / 'experimentally confirmed') "
            "despite relying only on computational bio-model outputs without cited wet-lab literature."
        )

    # Control calibration check on active ledger
    warnings.extend(_check_ledger_controls(db, scope_key))

    penalty = min(60, len(critical) * 18 + len(warnings) * 4)
    return VerificationReport(
        ok=not critical,
        critical_issues=critical,
        warnings=warnings,
        verified_ids=verified_ids,
        ungrounded_ids=ungrounded_ids,
        verified_mutations=ver_muts,
        score_penalty=penalty,
    )


def audit_turn(
    answer: str,
    *,
    messages: list[dict],
    turn_start: int = 0,
    request: str = "",
    db=None,
    scope_key: str = "",
    extra_corpus: list[str] | None = None,
) -> VerificationReport:
    """Audit an orchestrator turn's draft answer against its full turn messages + project DB."""
    extras = [request] + list(extra_corpus or ())
    corpus = _build_corpus(messages, start_index=turn_start, extra_texts=extras)
    has_elided = '"elided": true' in corpus or '"elided":true' in corpus
    # Detect whether turn invoked bio-model runs without literature tools
    outcomes = [(m.get("_name") or m.get("name"), _outcome(m))
                for m in messages[max(0, turn_start):] if m.get("role") == "tool"]
    tool_names = {name for name, result in outcomes if not _failed(result)}
    used_models = bool(tool_names & {"run_model", "run_models", "job_scores", "compare_jobs", "cellgemma_predict",
                                     "run_simulation", "submit_simulation_batch", "analyse_trajectory",
                                     "prepare_simulation", "run_quantum_circuit"})
    used_lit = bool(tool_names & {"paper_search", "pubmed_search", "pubmed_abstract", "library_search",
                                  "library_read", "scholar_search", "deep_research"})
    report = audit_answer(
        answer,
        corpus=corpus,
        db=db,
        scope_key=scope_key,
        has_elided=has_elided,
        used_models_only=used_models and not used_lit,
    )
    executions = [result for name, result in outcomes if name in {"run_command", "run_python", "python_session"}]
    if executions and not any(r.get("exit_code") == 0 and not _failed(r) for r in executions):
        if re.search(r"\b(?:all tests passed|the (?:script|command|cell|tests?) (?:ran successfully|passed|succeeded)"
                     r"|exit code (?:was )?0)\b", answer, re.I):
            report.critical_issues.append("No successful code execution in this turn supports the reported success. "
                                          "Check the exit status and report any failure or missing result.")
            report.ok = False
            report.score_penalty = min(60, report.score_penalty + 18)
    return report


def tool_verify_claims(ctx: ToolContext, args: dict) -> dict:
    """Callable deterministic audit tool for Orchestrator, Red-Team Lead, and Reviewer subagents."""
    draft = str(args.get("text") or args.get("draft") or "").strip()
    evidence = str(args.get("evidence_corpus") or args.get("context") or "")
    scope = (ctx.extras or {}).get("scope")
    pid = getattr(scope, "project_id", None) if scope is not None else None
    skey = f"project:{int(pid)}" if pid is not None else f"user:{int(ctx.user_id)}"
    # Include existing project ledger & blackboard refs as legitimate grounded context
    extra_bits = [evidence]
    try:
        from . import campaign
        extra_bits.append(json.dumps(campaign.ledger_list(ctx.db, skey, limit=100), default=str))
        extra_bits.append(json.dumps(campaign.blackboard_read(ctx.db, skey, limit=30), default=str))
    except Exception:  # noqa: BLE001
        pass
    report = audit_answer(draft, corpus="\n".join(extra_bits), db=ctx.db, scope_key=skey)
    return report.as_dict()


VERIFIER_SPECS: list[ToolSpec] = [
    ToolSpec(
        name="verify_claims",
        description=(
            "Run a fast deterministic scientific audit on a draft report, hypothesis, or Team Lead deliverable: "
            "verifies every cited PMID/DOI/PDB/UniProt/ChEMBL/job_id/artifact against an evidence corpus & DB, "
            "validates SMILES via RDKit (syntax + PAINS), checks mutation wild-type residue indices against fetched "
            "sequences, reconciles job statuses, and checks for missing calibration controls."
        ),
        parameters={
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Draft answer, synthesis, or deliverable text to verify."},
                "evidence_corpus": {"type": "string", "description": "Tool outputs, sequences, or verified references this draft should rest on."},
            },
            "required": ["text"],
        },
        handler=tool_verify_claims,
        category="Journal",
        tags=("pack:journal",),
    ),
]
