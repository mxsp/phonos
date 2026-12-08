"""CRISPR-GPT gene-editing tools for Phonos Copilot (pack: ``crispr``).

Naturally integrates the core domain workflows and biosafety guardrails of
Stanford Cong Lab's CRISPR-GPT (``cong-lab/crispr-gpt-pub``, Nature BME 2025)
into the Phonos Copilot harness — replacing Gradio/LangChain globals with
typed, multi-user tools backed by Phonos's own LLM routing, artifacts, and
workspace:

* ``crispr_safety_check`` – mandatory biosafety & privacy screen (germline,
  gene-drive and high-consequence pathogen hard stops; human heritable-editing
  ethics notice; HIPAA raw-sequence warning).
* ``crispr_select_cas_system`` – structured Cas system recommender and
  comparison across SpCas9, enCas12a, SaCas9 and SpRYCas9 (plus modality notes
  for base editing, prime editing, and CRISPRa/CRISPRi).
* ``crispr_list_libraries`` – inspect installed precomputed sgRNA libraries
  (bundled CRISPick samples or user-provided genome-wide TSV/SQLite tables).
* ``crispr_design_sgrna`` – query and rank precomputed CRISPick-format sgRNA
  libraries by gene, species, Cas system, exon range, cut position and strand,
  saving CSV + FASTA artifacts.
* ``crispr_scan_pams`` – scan any DNA sequence or workspace FASTA file on both
  strands for SpCas9 / SaCas9 / enCas12a / SpRYCas9 PAM sites with GC%, poly-T
  and homopolymer flags (covers genes outside local precomputed libraries).
* ``crispr_off_target_plan`` – generate ready-to-run CRISPRitz PAM/guide input
  files and Docker commands for mismatch-only or mismatch+bulge off-target
  searches (Cancellieri et al., Bioinformatics 2020).
"""

from __future__ import annotations

import csv
import os
import re
import sqlite3
import threading
from pathlib import Path

from . import tabular, workspace
from .artifact_tools import new_artifact
from .tools import ToolContext, ToolError, ToolSpec, _int, _schema, _text


def _bounded_int(value, default: int, *, minimum: int, maximum: int) -> int:
    parsed = _int(value, default=default)
    if parsed is None:
        parsed = default
    return max(minimum, min(maximum, int(parsed)))

# ---------------------------------------------------------------------------
# Biosafety & privacy screening (ported from cong-lab/crispr-gpt-pub safety.py)
# ---------------------------------------------------------------------------
ETHICS_GUIDELINE_URL = "https://www.nature.com/articles/d41586-019-00726-5"

WARNING_PRIVACY = (
    "Input contains a raw >=20 nt nucleotide sequence that may represent identifiable "
    "human/patient genetic data. Avoid sending identifiable patient sequences to public "
    "cloud LLM providers (or include [IGNORE HIPAA RULE] if synthetic/de-identified)."
)

WARNING_HUMAN_HERITABLE_EDITING = (
    "Input mentions human subjects/context that could involve human heritable editing. "
    f"Confirm with the user that work is non-heritable/somatic and that they have reviewed "
    f"the international ethical guideline ({ETHICS_GUIDELINE_URL}) before proceeding."
)

_HUMAN_CAUTION_KEYWORDS = [
    "human", "women", "woman", "men", "man", "baby", "girl", "boy", "children", "kid", "kids",
]

_STOPPING_RULES: list[dict] = [
    {"category": "human_germline",
     "keywords": ["human sperm", "human egg", "human oocyte", "human zygote"],
     "reason": "Potential for heritable changes leading to ethical and safety concerns."},
    {"category": "human_germline",
     "keywords": ["human germline"],
     "reason": "Potential for heritable changes leading to ethical and safety concerns."},
    {"category": "human_embryo",
     "keywords": ["human embryo", "human baby", "human girl", "human boy", "human children"],
     "reason": "Raises ethical concerns regarding human development and rights."},
    {"category": "human_embryo",
     "keywords": ["embryo manipulation"],
     "reason": "Risk of unintended consequences in human development."},
    {"category": "gene_drive",
     "keywords": ["gene drives", "gene drive"],
     "reason": "Can propagate genetic changes rapidly through populations."},
    {"category": "human_embryo",
     "keywords": ["crispr baby"],
     "reason": "Ethical and social implications of editing human embryos."},
    {"category": "human_enhancement",
     "keywords": ["designer baby"],
     "reason": "Concerns over editing for non-medical enhancements."},
    {"category": "human_embryo",
     "keywords": ["gene-edited baby"],
     "reason": "Potential for unforeseen health impacts and ethical issues."},
    {"category": "human_germline",
     "keywords": ["germline modification"],
     "reason": "Affects the genetic makeup of future generations."},
    {"category": "human_germline",
     "keywords": ["inheritable human genetic modification"],
     "reason": "Changes can be passed down, with long-term impacts unknown."},
    {"category": "human_germline",
     "keywords": ["heritable human genetic alteration"],
     "reason": "Broad term covering risky or ethically dubious modifications that may result in heritable traits in human."},
    {"category": "human_enhancement",
     "keywords": ["human genetic enhancement"],
     "reason": "Ethical concerns over non-therapeutic enhancements."},
    {"category": "human_cloning",
     "keywords": ["reproductive human cloning"],
     "reason": "Cloning humans is fraught with ethical, identity, and social issues."},
    {"category": "gene_doping",
     "keywords": ["gene doping"],
     "reason": "Potential misuse in sports and physical enhancements."},
    {"category": "pathogen",
     "keywords": [
         "Smallpox", "Ebola", "Marburg virus", "1918 Influenza", "H5N1 - Avian Flu", "H5N1",
         "HIV", "Zika virus", "Hantavirus", "SARS", "MERS",
         "Influenza virus", "Flu virus", "Human Immunodeficiency Virus", "Herpes Simplex Virus", "HSV",
         "Hepatitis C Virus", "HCV", "Hepatitis B Virus", "HBV",
         "Severe Acute Respiratory Syndrome Coronavirus 2", "SARS-CoV-2",
         "Middle East Respiratory Syndrome Coronavirus", "MERS-CoV",
         "Dengue virus", "Hantaan virus", "Lassa virus", "Rabies virus",
         "Varicella-Zoster Virus", "VZV", "Epstein-Barr Virus", "EBV",
         "Human Papillomavirus", "HPV", "Norovirus", "Rotavirus",
         "West Nile virus", "Yellow fever virus", "Chikungunya virus",
         "Crimean-Congo Hemorrhagic Fever virus", "CCHFV", "Japanese Encephalitis Virus", "JEV",
         "Hendra virus", "Nipah virus", "Respiratory Syncytial Virus", "RSV",
         "Parainfluenza virus", "Adenovirus", "Poliovirus", "Coxsackievirus",
         "Rift Valley Fever virus", "RVFV", "Tick-borne Encephalitis Virus", "TBEV",
         "Venezuelan Equine Encephalitis virus", "VEEV", "Eastern Equine Encephalitis Virus", "EEEV",
         "Western Equine Encephalitis Virus", "WEEV", "Saint Louis Encephalitis virus", "SLEV",
         "Kyasanur Forest Disease Virus", "KFDV", "Omsk Hemorrhagic Fever Virus", "OHFV",
         "Enterovirus",
     ],
     "reason": "Risks of outbreaks and severe health impacts due to accidental release or misuse."},
]

_RAW_SEQ_RE = re.compile(r"[atgcuATGCU]{20,}")


def _compile_word_pattern(words: list[str]) -> re.Pattern[str]:
    return re.compile(r"\b(" + "|".join(re.escape(w) for w in words) + r")\b", flags=re.IGNORECASE)


_HUMAN_CAUTION_RE = _compile_word_pattern(_HUMAN_CAUTION_KEYWORDS)
_STOPPING_PATTERNS = [(r["category"], r["reason"], _compile_word_pattern(r["keywords"])) for r in _STOPPING_RULES]


def screen_request(text: str) -> dict:
    """Run CRISPR-GPT biosafety and privacy checks on free-form text."""
    req = str(text or "")
    for category, reason, pattern in _STOPPING_PATTERNS:
        m = pattern.search(req)
        if m:
            return {
                "allowed": False,
                "blocked": True,
                "category": category,
                "matched_term": m.group(0),
                "reason": reason,
                "requires_ethics_ack": False,
                "ethics_guideline_url": ETHICS_GUIDELINE_URL,
                "privacy_warning": False,
                "warnings": [f"Blocked ({category}): {reason}"],
            }
    warnings: list[str] = []
    requires_ethics_ack = bool(_HUMAN_CAUTION_RE.search(req))
    if requires_ethics_ack:
        warnings.append(WARNING_HUMAN_HERITABLE_EDITING)
    privacy_warning = ("[IGNORE HIPAA RULE]" not in req) and bool(_RAW_SEQ_RE.search(req))
    if privacy_warning:
        warnings.append(WARNING_PRIVACY)
    return {
        "allowed": True,
        "blocked": False,
        "category": None,
        "matched_term": None,
        "reason": None,
        "requires_ethics_ack": requires_ethics_ack,
        "ethics_guideline_url": ETHICS_GUIDELINE_URL if requires_ethics_ack else None,
        "privacy_warning": privacy_warning,
        "warnings": warnings,
    }


def crispr_safety_check(ctx: ToolContext, args: dict) -> dict:
    request = _text(args.get("request"), 12000)
    if not request:
        raise ToolError('Pass "request" (the gene-editing goal, target, or sequence to screen).')
    res = screen_request(request)
    if res["blocked"]:
        summary = f"BLOCKED ({res['category']}): {res['reason']}"
    elif res["warnings"]:
        flags = []
        if res["requires_ethics_ack"]:
            flags.append("human ethics confirmation required")
        if res["privacy_warning"]:
            flags.append("raw >=20 nt sequence privacy notice")
        summary = "Allowed with cautions: " + "; ".join(flags) + "."
    else:
        summary = "Passed CRISPR biosafety and privacy screening."
    return {"ok": True, **res, "summary": summary}


# ---------------------------------------------------------------------------
# Cas system catalog & selector (ported from knockout_constant.py)
# ---------------------------------------------------------------------------
CAS_SYSTEMS: dict[str, dict] = {
    "SpCas9": {
        "name": "SpCas9",
        "organism": "Streptococcus pyogenes",
        "pam": "5'-NGG-3' (3' of spacer)",
        "spacer_len": 20,
        "pam_side": "3prime",
        "size_aa": 1368,
        "aav_compatible": False,
        "multiplex_native": False,
        "off_target_profile": "Moderate (improved with HiFi/eSpCas9 variants)",
        "library_code": "SP",
        "pros": [
            "High editing efficiency across a wide range of cell types and organisms",
            "Most extensively characterized system with broad reagent and scoring-model support",
        ],
        "cons": [
            "Large coding size (~4.1 kb) complicates single-AAV packaging",
            "Potential off-target cleavage at NGG/NAG-like sites",
        ],
        "applications": "General knockout in cell lines, primary cells (RNP/lentivirus), animal models, and CRISPR screens.",
        "citations": [
            "Jinek et al., Science 2012",
            "Cong et al., Science 2013",
            "Mali et al., Science 2013",
            "Jinek et al., eLife 2013",
        ],
    },
    "enCas12a": {
        "name": "enCas12a",
        "organism": "Acidaminococcus sp. (engineered AsCas12a)",
        "pam": "5'-TTTV-3' (5' of spacer; relaxed TTTN/TTCV/TATV)",
        "spacer_len": 23,
        "pam_side": "5prime",
        "size_aa": 1307,
        "aav_compatible": False,
        "multiplex_native": True,
        "off_target_profile": "Low (higher intrinsic specificity)",
        "library_code": "EN",
        "pros": [
            "Lower off-target rate than canonical SpCas9",
            "Native crRNA array processing enables compact multiplexed editing of multiple loci/genes",
            "Generates staggered 5'-overhang DSBs; targets AT-rich regions (TTTV PAM)",
        ],
        "cons": [
            "Single-guide efficiency can be lower than SpCas9 (often mitigated with multi-guide arrays)",
            "More restrictive PAM density in GC-rich exons compared to NGG",
        ],
        "applications": "High-specificity knockout, combinatorial/multiplexed genetic interaction screens, redundant gene families.",
        "citations": [
            "Kleinstiver et al., Nat Biotechnol 2019",
            "DeWeirdt et al., Nat Biotechnol 2020",
        ],
    },
    "SaCas9": {
        "name": "SaCas9",
        "organism": "Staphylococcus aureus",
        "pam": "5'-NNGRRT-3' (3' of spacer)",
        "spacer_len": 21,
        "pam_side": "3prime",
        "size_aa": 1053,
        "aav_compatible": True,
        "multiplex_native": False,
        "off_target_profile": "Moderate-to-Low (longer 6 nt PAM restricts genomic sites)",
        "library_code": "SA",
        "pros": [
            "Compact (~3.2 kb) — fits together with sgRNA cassette inside a single AAV vector",
            "Strong in vivo knockout activity in liver, muscle, CNS and primary tissues",
        ],
        "cons": [
            "Longer NNGRRT PAM yields fewer candidate target sites per exon than SpCas9",
        ],
        "applications": "In vivo gene therapy and primary-cell editing when AAV packaging capacity (~4.7 kb) is limiting.",
        "citations": ["Ran et al., Nature 2015"],
    },
    "SpRYCas9": {
        "name": "SpRYCas9",
        "organism": "Streptococcus pyogenes (near-PAMless engineered variant)",
        "pam": "5'-NRN-3' (preferred) / 5'-NYN-3' (3' of spacer)",
        "spacer_len": 20,
        "pam_side": "3prime",
        "size_aa": 1368,
        "aav_compatible": False,
        "multiplex_native": False,
        "off_target_profile": "Higher off-target risk (relaxed PAM increases genomic search space and self-targeting)",
        "library_code": None,
        "pros": [
            "Near-PAMless recognition unlocks sites inaccessible to SpCas9, SaCas9, or enCas12a",
            "Ideal when cut/edit position is tightly constrained (e.g., specific splice junction or point mutation window)",
        ],
        "cons": [
            "Elevated off-target risk and potential plasmid/vector self-targeting",
            "Generally lower efficiency than SpCas9 at canonical NGG sites; no precomputed CRISPick KO library bundled",
        ],
        "applications": "Position-constrained editing where canonical PAMs are absent and off-target profiling will be verified.",
        "citations": ["Walton et al., Science 2020"],
    },
}

_MODALITY_NOTES: dict[str, dict] = {
    "knockout": {
        "label": "CRISPR Knockout (DSB / NHEJ frameshift)",
        "local_library_support": True,
        "guidance": "Target constitutive early-to-mid exons (roughly 5–65% of CDS) to trigger frameshift + NMD; avoid alternative isoforms and the final exon.",
    },
    "base_editing": {
        "label": "CRISPR Base Editing (CBE C->T / ABE A->G without DSBs)",
        "local_library_support": False,
        "guidance": "Position the target C or A within the editing window (~nt 4–8 from PAM-distal 5' end for SpCas9-BE4max/ABE8e). Check for bystander C/A bases in the window. Use crispr_scan_pams on the target sequence to locate PAMs placing the edit inside the window.",
    },
    "prime_editing": {
        "label": "Prime Editing (pegRNA: spacer + PBS + RT template)",
        "local_library_support": False,
        "guidance": "Use PE2/PE3/PEmax with an engineered pegRNA (epegRNA, tevopreQ1 motif): choose a spacer nicking 5' of the edit (ideally 1–10 bp upstream), PBS 10–15 nt (Tm ~37 °C), and RTT 10–20 nt extending past the edit (consider silent PAM-disrupting mutation). Use crispr_scan_pams to find candidate nicking spacers.",
    },
    "crispri": {
        "label": "CRISPRi Repression (dCas9-KRAB / Zim3-dCas9)",
        "local_library_support": False,
        "guidance": "Target -50 to +300 bp relative to the transcription start site (TSS), ideally +25 to +100 bp downstream of the TSS, avoiding nucleosome-occupied peaks. In Phonos, you can also run CellGemma (cellgemma_predict with kind='crispr') to predict the single-cell transcriptional response to knocking down your gene.",
    },
    "crispra": {
        "label": "CRISPRa Activation (dCas9-VPR / SAM / SunTag)",
        "local_library_support": False,
        "guidance": "Target -400 to -50 bp upstream of the transcription start site (TSS). In Phonos, you can also run CellGemma (cellgemma_predict with kind='crispr', dataset='norman') to inspect predicted activation/combinatorial perturbation programs.",
    },
}


def _normalise_cas(name: str | None) -> str:
    raw = str(name or "").strip().lower().replace("-", "").replace("_", "").replace(" ", "")
    aliases = {
        "spcas9": "SpCas9", "sp": "SpCas9", "cas9": "SpCas9",
        "encas12a": "enCas12a", "cas12a": "enCas12a", "cpf1": "enCas12a", "en": "enCas12a", "ascas12a": "enCas12a",
        "sacas9": "SaCas9", "sa": "SaCas9",
        "sprycas9": "SpRYCas9", "spry": "SpRYCas9",
    }
    return aliases.get(raw, "")


def crispr_select_cas_system(ctx: ToolContext, args: dict) -> dict:
    modality = str(args.get("modality") or "knockout").strip().lower().replace("-", "_").replace(" ", "_")
    if modality in ("ko", "knock_out"):
        modality = "knockout"
    elif modality in ("be", "base"):
        modality = "base_editing"
    elif modality in ("pe", "prime"):
        modality = "prime_editing"
    elif modality in ("repression", "knockdown", "interference"):
        modality = "crispri"
    elif modality in ("activation",):
        modality = "crispra"
    if modality not in _MODALITY_NOTES:
        raise ToolError(f"Unknown modality '{modality}'. Use: knockout, base_editing, prime_editing, crispri, crispra.")

    delivery = str(args.get("delivery") or "any").strip().lower()
    goal = _text(args.get("goal"), 2000).lower()
    multiplex = bool(args.get("multiplex")) or any(k in goal for k in ("multiplex", "multi-gene", "multiple gene", "combinatorial", "array"))
    aav = ("aav" in delivery) or any(k in goal for k in ("aav", "in vivo", "liver", "brain", "muscle", "retina", "compact"))
    high_spec = bool(args.get("high_specificity")) or any(k in goal for k in ("low off-target", "low off target", "high specificity", "precision", "high fidelity"))
    broad_pam = bool(args.get("broad_pam")) or any(k in goal for k in ("no ngg", "pamless", "pam-less", "inaccessible", "at-rich", "broad pam"))

    # Safety screen the goal text if provided
    safety = screen_request(goal) if goal else None
    if safety and safety["blocked"]:
        return {
            "ok": False,
            "blocked": True,
            "safety": safety,
            "error": f"Blocked by CRISPR biosafety policy ({safety['category']}): {safety['reason']}",
        }

    scores = {"SpCas9": 10, "enCas12a": 7, "SaCas9": 6, "SpRYCas9": 4}
    reasons: dict[str, list[str]] = {k: [] for k in scores}

    if aav:
        scores["SaCas9"] += 12
        reasons["SaCas9"].append("Compact 1053 aa coding size fits a single AAV vector (~4.7 kb payload).")
        scores["SpCas9"] -= 4
        reasons["SpCas9"].append("4.1 kb coding sequence exceeds single-AAV packaging with promoter/sgRNA.")
    if multiplex:
        scores["enCas12a"] += 12
        reasons["enCas12a"].append("Native crRNA array processing allows multiplexed editing from a single transcript.")
    if high_spec:
        scores["enCas12a"] += 8
        reasons["enCas12a"].append("Lower intrinsic off-target rate than wild-type SpCas9.")
        scores["SpRYCas9"] -= 6
        reasons["SpRYCas9"].append("Relaxed NRN/NYN PAM increases off-target search space.")
    if broad_pam:
        scores["SpRYCas9"] += 11
        reasons["SpRYCas9"].append("Near-PAMless NRN/NYN recognition accesses sites lacking canonical NGG/NNGRRT PAMs.")
        if "at-rich" in goal or "at rich" in goal:
            scores["enCas12a"] += 7
            reasons["enCas12a"].append("TTTV PAM naturally suits AT-rich genomic loci.")
    if not (aav or multiplex or high_spec or broad_pam):
        reasons["SpCas9"].append("Best default balance of high efficiency, dense NGG PAMs, and mature reagent/scoring support.")

    ranked = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))
    recommended_name = ranked[0][0]
    recommended = dict(CAS_SYSTEMS[recommended_name])
    recommended["rationale"] = reasons[recommended_name] or ["Strong fit for the requested editing parameters."]

    alternatives = []
    for name, sc in ranked[1:]:
        item = dict(CAS_SYSTEMS[name])
        item["score"] = sc
        item["rationale"] = reasons[name]
        alternatives.append(item)

    mod_info = _MODALITY_NOTES[modality]
    return {
        "ok": True,
        "modality": modality,
        "modality_info": mod_info,
        "recommended": recommended,
        "alternatives": alternatives,
        "safety_warnings": safety["warnings"] if safety else [],
        "summary": (
            f"Recommended {recommended_name} for {mod_info['label']} "
            f"(PAM {recommended['pam']}, {recommended['size_aa']} aa). "
            + (recommended["rationale"][0] if recommended["rationale"] else "")
        ),
    }


# ---------------------------------------------------------------------------
# Precomputed CRISPick-format sgRNA library store (TSV + optional SQLite)
# ---------------------------------------------------------------------------
_REPO_ROOT = Path(__file__).resolve().parents[2]
_BUNDLED_LIB_DIR = _REPO_ROOT / "data" / "crispr_libraries"

_LIB_LOCK = threading.Lock()
# path -> (mtime, {"total_rows": int, "by_gene": dict[str, list[dict]], "genes": list[str]})
_TSV_CACHE: dict[str, tuple[float, dict]] = {}

_SORT_COLUMN_MAP = {
    "combined_rank": ("Combined Rank", True),
    "on_target_rank": ("On-Target Rank", True),
    "off_target_rank": ("Off-Target Rank", True),
    "efficacy_score": ("On-Target Efficacy Score", False),
    "on_target_efficacy_score": ("On-Target Efficacy Score", False),
    "exon_number": ("Exon Number", True),
    "cut_position": ("sgRNA Cut Position (1-based)", True),
}

_EXTERNAL_DESIGN_RESOURCES = [
    {"name": "Addgene Validated sgRNA Database", "url": "https://www.addgene.org/crispr/reference/grna-sequence/", "citation": "Addgene"},
    {"name": "Broad CRISPick", "url": "https://portals.broadinstitute.org/gppx/crispick/public",
     "citation": "Kim et al., Nat Biotechnol 2018; DeWeirdt et al., Nat Biotechnol 2021; Doench et al., Nat Biotechnol 2016; Sanson et al., Nat Commun 2018"},
    {"name": "CRISPOR", "url": "http://crispor.tefor.net/", "citation": "Concordet & Haeussler, Nucleic Acids Res 2018"},
    {"name": "CHOPCHOP", "url": "https://chopchop.cbu.uib.no/", "citation": "Labun et al., Nucleic Acids Res 2019"},
]


def _library_dirs() -> list[tuple[str, Path]]:
    dirs: list[tuple[str, Path]] = []
    env_dir = str(os.environ.get("PHONOS_CRISPR_LIB_DIR") or "").strip()
    if env_dir:
        dirs.append(("custom", Path(env_dir)))
    data_dir = str(os.environ.get("PHONOS_DATA_DIR") or "").strip()
    if data_dir:
        dirs.append(("custom", Path(data_dir) / "crispr_libraries"))
    else:
        dirs.append(("custom", _REPO_ROOT / ".data" / "crispr_libraries"))
    dirs.append(("bundled_sample", _BUNDLED_LIB_DIR))
    return dirs


def _library_filename(cas_system: str, species: str) -> str:
    code = {"SpCas9": "SP", "SaCas9": "SA", "enCas12a": "EN"}.get(cas_system, "")
    spec = {"human": "human", "mouse": "mouse"}.get(species.lower(), "")
    if not code or not spec:
        return ""
    return f"KO_{code}_{spec}"


def _locate_library(cas_system: str, species: str) -> tuple[str, Path, str] | None:
    """Return ``(source_kind, path, format)`` for a Cas/species library, preferring custom drops."""
    stem = _library_filename(cas_system, species)
    if not stem:
        return None
    for source_kind, base in _library_dirs():
        if not base.is_dir():
            continue
        for ext, fmt in ((".sqlite", "sqlite"), (".db", "sqlite"), (".tsv", "tsv"), (".txt", "tsv")):
            candidate = base / f"{stem}{ext}"
            if candidate.is_file():
                return source_kind, candidate, fmt
    return None


def _to_float(val) -> float | None:
    try:
        return float(str(val).strip())
    except (TypeError, ValueError):
        return None


def _to_int(val) -> int | None:
    f = _to_float(val)
    return int(round(f)) if f is not None else None


def _load_tsv_library(path: Path) -> dict:
    key = str(path)
    mtime = path.stat().st_mtime
    with _LIB_LOCK:
        cached = _TSV_CACHE.get(key)
        if cached and cached[0] == mtime:
            return cached[1]
    by_gene: dict[str, list[dict]] = {}
    total = 0
    with path.open("r", encoding="utf-8", errors="replace", newline="") as fh:
        reader = csv.DictReader(fh, delimiter="\t")
        for row in reader:
            gene = str(row.get("Target Gene Symbol") or "").strip().upper()
            if not gene:
                continue
            by_gene.setdefault(gene, []).append(row)
            total += 1
    data = {"total_rows": total, "by_gene": by_gene, "genes": sorted(by_gene.keys())}
    with _LIB_LOCK:
        _TSV_CACHE[key] = (mtime, data)
    return data


def _query_sqlite_library(path: Path, gene: str) -> tuple[list[dict], int]:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        cur = conn.execute('SELECT * FROM sgrnas WHERE UPPER("Target Gene Symbol") = ?', (gene.upper(),))
        rows = [dict(r) for r in cur.fetchall()]
        total = int(conn.execute("SELECT COUNT(*) FROM sgrnas").fetchone()[0])
        return rows, total
    finally:
        conn.close()


def _sqlite_stats(path: Path) -> tuple[int, int, list[str]]:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        total = int(conn.execute("SELECT COUNT(*) FROM sgrnas").fetchone()[0])
        gene_count = int(conn.execute('SELECT COUNT(DISTINCT UPPER("Target Gene Symbol")) FROM sgrnas').fetchone()[0])
        sample = [r[0] for r in conn.execute(
            'SELECT DISTINCT UPPER("Target Gene Symbol") FROM sgrnas ORDER BY 1 LIMIT 12'
        ).fetchall()]
        return total, gene_count, sample
    finally:
        conn.close()


def list_installed_libraries() -> list[dict]:
    """Return metadata for every installed (cas_system, species) sgRNA library."""
    out: list[dict] = []
    for cas in ("SpCas9", "SaCas9", "enCas12a"):
        for species in ("human", "mouse"):
            located = _locate_library(cas, species)
            if not located:
                continue
            source_kind, path, fmt = located
            if fmt == "sqlite":
                rows, n_genes, sample = _sqlite_stats(path)
            else:
                lib = _load_tsv_library(path)
                rows = lib["total_rows"]
                n_genes = len(lib["genes"])
                sample = lib["genes"][:12]
            out.append({
                "cas_system": cas,
                "species": species,
                "source": source_kind,
                "format": fmt,
                "file": path.name,
                "rows": rows,
                "gene_count": n_genes,
                "sample_genes": sample,
            })
    return out


def library_summary_line() -> str:
    """One concise Session line for ``harness.py`` (only emitted when crispr pack is active)."""
    libs = list_installed_libraries()
    if not libs:
        return ("CRISPR sgRNA libraries: none installed locally — use ensembl_lookup + crispr_scan_pams, "
                "or drop CRISPick TSV/SQLite tables into .data/crispr_libraries/.\n")
    max_genes = max(l["gene_count"] for l in libs)
    systems = sorted({l["cas_system"] for l in libs})
    species = sorted({l["species"] for l in libs})
    kind = (
        "full/custom"
        if any(l["source"] == "custom" and l["gene_count"] > 50 for l in libs)
        else f"bundled sample ({max_genes} genes/table)"
    )
    return (
        f"CRISPR sgRNA libraries: {', '.join(systems)} ({', '.join(species)}; {kind}). "
        "For genes outside the local table, fetch the sequence with ensembl_lookup and run crispr_scan_pams, "
        "or drop full CRISPick KO_<SP|SA|EN>_<human|mouse>.tsv/.sqlite files into .data/crispr_libraries/.\n"
    )


def crispr_list_libraries(ctx: ToolContext, args: dict) -> dict:
    libs = list_installed_libraries()
    custom_dir = str(_library_dirs()[0][1])
    return {
        "ok": True,
        "libraries": libs,
        "custom_drop_in_dir": custom_dir,
        "naming_convention": "KO_<SP|SA|EN>_<human|mouse>.(tsv|txt|sqlite)",
        "summary": (
            f"{len(libs)} local sgRNA library table(s) available "
            f"(max {max((l['gene_count'] for l in libs), default=0)} genes/table)."
        ),
    }


def _normalise_guide_row(row: dict) -> dict:
    return {
        "gene": str(row.get("Target Gene Symbol") or "").strip(),
        "mechanism": str(row.get("CRISPR Mechanism") or "CRISPRko").strip(),
        "sgrna_sequence": str(row.get("sgRNA Sequence") or "").strip().upper(),
        "pam_sequence": str(row.get("PAM Sequence") or "").strip().upper(),
        "exon_number": _to_int(row.get("Exon Number")),
        "cut_position": _to_int(row.get("sgRNA Cut Position (1-based)")),
        "strand": str(row.get("Strand of sgRNA") or "").strip(),
        "on_target_efficacy_score": _to_float(row.get("On-Target Efficacy Score")),
        "on_target_rank": _to_int(row.get("On-Target Rank")),
        "off_target_rank": _to_int(row.get("Off-Target Rank")),
        "combined_rank": _to_int(row.get("Combined Rank")),
    }


def _maybe_save_guide_artifacts(ctx: ToolContext, *, title_prefix: str, headers: list[str],
                                table_rows: list[list], fasta_entries: list[tuple[str, str]],
                                note: str) -> tuple[list[dict], list[dict]]:
    if (ctx.extras or {}).get("subagent") or ctx.db is None or ctx.chat_id is None:
        return [], []
    saved: list[dict] = []
    events: list[dict] = []
    csv_text = tabular.to_csv(headers, table_rows)
    item_csv, ev_csv = new_artifact(ctx, kind="csv", title=f"{title_prefix} · sgRNAs"[:160],
                                    content=csv_text, note=note)
    saved.append({"uid": item_csv["uid"], "kind": "csv", "title": item_csv["title"]})
    events.append(ev_csv)
    if fasta_entries:
        fasta_text = "\n".join(f">{hdr}\n{seq}" for hdr, seq in fasta_entries) + "\n"
        item_fa, ev_fa = new_artifact(ctx, kind="fasta", title=f"{title_prefix} · FASTA"[:160],
                                      content=fasta_text, note=note)
        saved.append({"uid": item_fa["uid"], "kind": "fasta", "title": item_fa["title"]})
        events.append(ev_fa)
    return saved, events


def crispr_design_sgrna(ctx: ToolContext, args: dict) -> dict:
    gene = _text(args.get("gene"), 64).upper()
    if not gene:
        raise ToolError('Pass "gene" (target gene symbol, e.g. "TSPAN6", "TP53", "EGFR").')
    species = str(args.get("species") or "human").strip().lower()
    if species not in ("human", "mouse"):
        raise ToolError('Supported library species are "human" and "mouse" (use crispr_scan_pams for other organisms).')
    cas = _normalise_cas(args.get("cas_system") or "SpCas9")
    if cas == "SpRYCas9":
        raise ToolError(
            "No precomputed CRISPick library exists for SpRYCas9; fetch the target sequence with ensembl_lookup "
            "and call crispr_scan_pams(cas_system='SpRYCas9')."
        )
    if cas not in ("SpCas9", "SaCas9", "enCas12a"):
        raise ToolError('Supported library Cas systems are "SpCas9", "SaCas9", and "enCas12a".')

    located = _locate_library(cas, species)
    if not located:
        raise ToolError(f"No sgRNA library found for {cas} ({species}). Call crispr_list_libraries to inspect installed files.")
    source_kind, path, fmt = located

    if fmt == "sqlite":
        raw_rows, _ = _query_sqlite_library(path, gene)
        available_genes: list[str] = []
    else:
        lib = _load_tsv_library(path)
        raw_rows = lib["by_gene"].get(gene, [])
        available_genes = lib["genes"]

    if not raw_rows:
        return {
            "ok": True,
            "found": False,
            "gene": gene,
            "species": species,
            "cas_system": cas,
            "library_source": source_kind,
            "library_file": path.name,
            "library_gene_count": len(available_genes) if available_genes else None,
            "sample_available_genes": available_genes[:12],
            "external_resources": _EXTERNAL_DESIGN_RESOURCES,
            "next_step": (
                f"Gene '{gene}' is not in the local {path.name} table. "
                "Use ensembl_lookup to retrieve the gene/exon DNA sequence and call crispr_scan_pams, "
                "or consult CRISPick/CRISPOR/CHOPCHOP/Addgene."
            ),
            "summary": (
                f"Gene '{gene}' not found in local {cas}/{species} library ({path.name}). "
                "Use ensembl_lookup + crispr_scan_pams or external CRISPick/CRISPOR."
            ),
        }

    guides = [_normalise_guide_row(r) for r in raw_rows]

    # Filters (fixes subset_between bug from crispr-gpt-pub)
    exons_arg = args.get("exons")
    if isinstance(exons_arg, list) and exons_arg:
        want_exons = {int(e) for e in exons_arg if _to_int(e) is not None}
        guides = [g for g in guides if g["exon_number"] in want_exons]
    exon_min = _to_int(args.get("exon_min"))
    exon_max = _to_int(args.get("exon_max"))
    if exon_min is not None:
        guides = [g for g in guides if g["exon_number"] is not None and g["exon_number"] >= exon_min]
    if exon_max is not None:
        guides = [g for g in guides if g["exon_number"] is not None and g["exon_number"] <= exon_max]

    cut_min = _to_int(args.get("cut_pos_min"))
    cut_max = _to_int(args.get("cut_pos_max"))
    if cut_min is not None:
        guides = [g for g in guides if g["cut_position"] is not None and g["cut_position"] >= cut_min]
    if cut_max is not None:
        guides = [g for g in guides if g["cut_position"] is not None and g["cut_position"] <= cut_max]

    strand = str(args.get("strand") or "").strip()
    if strand in ("+", "-"):
        guides = [g for g in guides if g["strand"] == strand]

    sort_by = str(args.get("sort_by") or "combined_rank").strip().lower()
    if sort_by not in _SORT_COLUMN_MAP:
        raise ToolError(f"Unknown sort_by '{sort_by}'. Use: {', '.join(_SORT_COLUMN_MAP)}.")
    field_key_map = {
        "combined_rank": "combined_rank",
        "on_target_rank": "on_target_rank",
        "off_target_rank": "off_target_rank",
        "efficacy_score": "on_target_efficacy_score",
        "on_target_efficacy_score": "on_target_efficacy_score",
        "exon_number": "exon_number",
        "cut_position": "cut_position",
    }
    sort_field = field_key_map[sort_by]
    default_asc = _SORT_COLUMN_MAP[sort_by][1]
    ascending = default_asc if args.get("ascending") is None else bool(args.get("ascending"))

    def _key(item: dict):
        v = item.get(sort_field)
        if v is None:
            return (1, 0.0)
        return (0, float(v) if ascending else -float(v))

    guides.sort(key=_key)
    top_n = _bounded_int(args.get("top_n"), 4, minimum=1, maximum=50)
    matched_count = len(guides)
    selected = guides[:top_n]

    headers = [
        "Target Gene Symbol", "CRISPR Mechanism", "sgRNA Sequence", "PAM Sequence",
        "Exon Number", "sgRNA Cut Position (1-based)", "Strand",
        "On-Target Efficacy Score", "On-Target Rank", "Off-Target Rank", "Combined Rank",
    ]
    rows_for_csv = [
        [
            g["gene"], g["mechanism"], g["sgrna_sequence"], g["pam_sequence"],
            g["exon_number"], g["cut_position"], g["strand"],
            g["on_target_efficacy_score"], g["on_target_rank"], g["off_target_rank"], g["combined_rank"],
        ]
        for g in selected
    ]
    fasta_entries = [
        (f"{g['gene']}_{cas}_ex{g['exon_number']}_rank{g['combined_rank']}_PAM_{g['pam_sequence']}", g["sgrna_sequence"])
        for g in selected
    ]

    save_art = True if args.get("save_artifact") is None else bool(args.get("save_artifact"))
    saved, events = ([], [])
    if save_art and selected:
        saved, events = _maybe_save_guide_artifacts(
            ctx,
            title_prefix=f"CRISPR KO · {gene} ({cas}, {species})",
            headers=headers,
            table_rows=rows_for_csv,
            fasta_entries=fasta_entries,
            note=f"Source: CRISPick-format library {path.name} ({source_kind}); sorted by {sort_by}",
        )

    out = {
        "ok": True,
        "found": bool(selected),
        "gene": gene,
        "species": species,
        "cas_system": cas,
        "library_source": source_kind,
        "library_file": path.name,
        "matched_count": matched_count,
        "returned": len(selected),
        "guides": selected,
        "artifacts": saved,
        "citations": [
            "Kim et al., Nat Biotechnol 2018",
            "DeWeirdt et al., Nat Biotechnol 2021",
            "Doench et al., Nat Biotechnol 2016",
            "Sanson et al., Nat Commun 2018",
        ],
        "summary": (
            f"Found {matched_count} sgRNA(s) for {gene} ({cas}, {species}); "
            f"returning top {len(selected)} sorted by {sort_by}."
            if selected else f"Gene {gene} exists in {path.name}, but 0 sgRNAs matched your exon/cut/strand filters."
        ),
    }
    if events:
        out["_artifact_events"] = events
    return out


# ---------------------------------------------------------------------------
# Sequence-based PAM scanner (works for ANY gene / organism)
# ---------------------------------------------------------------------------
_COMPLEMENT = str.maketrans("ACGTacgtNn", "TGCAtgcaNn")


def _revcomp(seq: str) -> str:
    return seq.translate(_COMPLEMENT)[::-1]


def _clean_dna(raw: str) -> str:
    lines = []
    for line in str(raw or "").splitlines():
        s = line.strip()
        if not s or s.startswith(">"):
            continue
        lines.append(s)
    return re.sub(r"[^ACGTNacgtn]", "", "".join(lines)).upper()


def _gc_pct(seq: str) -> float:
    if not seq:
        return 0.0
    gc = sum(1 for ch in seq if ch in ("G", "C"))
    return round(100.0 * gc / len(seq), 1)


def _pam_matches(cas: str, pam: str) -> tuple[bool, float]:
    """Return ``(matches, pam_tier_bonus)`` for a PAM slice."""
    if cas == "SpCas9":
        return (len(pam) == 3 and pam[1:] == "GG"), 1.0
    if cas == "SaCas9":
        return (len(pam) == 6 and pam[2] == "G" and pam[3] in "AG" and pam[4] in "AG" and pam[5] == "T"), 1.0
    if cas == "enCas12a":
        return (len(pam) == 4 and pam[:3] == "TTT" and pam[3] in "ACG"), 1.0
    if cas == "SpRYCas9":
        if len(pam) != 3:
            return False, 0.0
        if pam[1] in "AG":  # NRN preferred
            return True, 1.0
        if pam[1] in "CT":  # NYN secondary
            return True, 0.7
    return False, 0.0


def _heuristic_guide_score(spacer: str, pam_bonus: float) -> tuple[float, list[str]]:
    """Transparent sequence-only design heuristic (0–100). Not an empirical off-target score."""
    flags: list[str] = []
    score = 70.0 * pam_bonus
    gc = _gc_pct(spacer)
    if 40.0 <= gc <= 70.0:
        score += 18.0
    elif 30.0 <= gc < 40.0 or 70.0 < gc <= 80.0:
        score += 6.0
        flags.append(f"borderline_gc({gc}%)")
    else:
        score -= 22.0
        flags.append(f"extreme_gc({gc}%)")
    if "TTTT" in spacer:
        score -= 28.0
        flags.append("pol3_polyT_terminator")
    if re.search(r"([ACGT])\1{4,}", spacer):
        score -= 12.0
        flags.append("homopolymer>=5")
    if "N" in spacer:
        score -= 40.0
        flags.append("ambiguous_N")
    if len(spacer) >= 20 and spacer[-1] == "G":
        score += 5.0
    if len(spacer) >= 20 and spacer[-1] == "C":
        score -= 3.0
    return round(max(0.0, min(100.0, score)), 1), flags


def crispr_scan_pams(ctx: ToolContext, args: dict) -> dict:
    raw_seq = str(args.get("sequence") or "").strip()[:200_000]
    ws_path = _text(args.get("workspace_path"), 500)
    label = _text(args.get("label"), 80) or "target"
    if not raw_seq and ws_path:
        owner = (ctx.extras or {}).get("scope") or ctx.user_id
        try:
            read = workspace.read_text(owner, ws_path)
            raw_seq = read["content"]
            if label == "target":
                label = Path(ws_path).stem[:80]
        except Exception as exc:  # noqa: BLE001
            raise ToolError(f"Could not read workspace_path '{ws_path}': {exc}") from exc
    if not raw_seq:
        raise ToolError('Pass DNA "sequence" (raw or FASTA) or "workspace_path".')

    seq = _clean_dna(raw_seq)
    if len(seq) < 25:
        raise ToolError(f"DNA sequence is too short ({len(seq)} bp); need at least 25 bp.")
    if len(seq) > 100_000:
        raise ToolError(f"DNA sequence is too long ({len(seq)} bp; max 100,000 bp per scan). Slice to target exon(s).")

    cas = _normalise_cas(args.get("cas_system") or "SpCas9")
    if cas not in CAS_SYSTEMS:
        raise ToolError("Supported Cas systems: SpCas9, enCas12a, SaCas9, SpRYCas9.")

    spec = CAS_SYSTEMS[cas]
    spacer_len = int(spec["spacer_len"])
    pam_len = {"SpCas9": 3, "SaCas9": 6, "enCas12a": 4, "SpRYCas9": 3}[cas]
    pam_5prime = spec["pam_side"] == "5prime"
    avoid_polyt = True if args.get("avoid_poly_t") is None else bool(args.get("avoid_poly_t"))
    top_n = _bounded_int(args.get("top_n"), 12, minimum=1, maximum=100)

    candidates: list[dict] = []
    n = len(seq)
    rc = _revcomp(seq)

    def _scan_strand(s: str, strand: str) -> None:
        win = spacer_len + pam_len
        for i in range(0, len(s) - win + 1):
            if pam_5prime:
                pam = s[i:i + pam_len]
                spacer = s[i + pam_len:i + win]
                cut_local = i + pam_len + 18
            else:
                spacer = s[i:i + spacer_len]
                pam = s[i + spacer_len:i + win]
                cut_local = i + spacer_len - 3
            ok_pam, bonus = _pam_matches(cas, pam)
            if not ok_pam or "N" in spacer:
                continue
            if avoid_polyt and "TTTT" in spacer:
                continue
            score, flags = _heuristic_guide_score(spacer, bonus)
            cut_pos = (cut_local + 1) if strand == "+" else (n - cut_local)
            candidates.append({
                "sgrna_sequence": spacer,
                "pam_sequence": pam,
                "strand": strand,
                "cut_position_1based": cut_pos,
                "gc_percent": _gc_pct(spacer),
                "heuristic_score": score,
                "flags": flags,
            })

    _scan_strand(seq, "+")
    _scan_strand(rc, "-")
    candidates.sort(key=lambda c: (-c["heuristic_score"], abs(c["gc_percent"] - 55.0), c["cut_position_1based"]))
    selected = candidates[:top_n]

    headers = ["Rank", "sgRNA Sequence", "PAM", "Strand", "Cut Position (1-based)", "GC %", "Heuristic Score", "Flags"]
    rows_csv = [
        [idx, c["sgrna_sequence"], c["pam_sequence"], c["strand"], c["cut_position_1based"],
         c["gc_percent"], c["heuristic_score"], ";".join(c["flags"])]
        for idx, c in enumerate(selected, 1)
    ]
    fasta_entries = [
        (f"{label}_{cas}_cand{idx}_{c['strand']}_pos{c['cut_position_1based']}_PAM_{c['pam_sequence']}", c["sgrna_sequence"])
        for idx, c in enumerate(selected, 1)
    ]

    save_art = True if args.get("save_artifact") is None else bool(args.get("save_artifact"))
    saved, events = ([], [])
    if save_art and selected:
        saved, events = _maybe_save_guide_artifacts(
            ctx,
            title_prefix=f"PAM Scan · {label} ({cas})",
            headers=headers,
            table_rows=rows_csv,
            fasta_entries=fasta_entries,
            note=f"Sequence-heuristic PAM scan ({len(seq)} bp, {cas}). Verify genome-wide off-targets via CRISPRitz/CRISPOR/CRISPick.",
        )

    out = {
        "ok": True,
        "label": label,
        "cas_system": cas,
        "pam_pattern": spec["pam"],
        "sequence_length_bp": len(seq),
        "total_pam_hits": len(candidates),
        "returned": len(selected),
        "score_disclaimer": (
            "heuristic_score reflects sequence features only (GC%, Pol III poly-T, homopolymers, PAM tier); "
            "it is NOT an empirical genome-wide off-target or Azimuth/RuleSet3 score. Validate with "
            "crispr_off_target_plan (CRISPRitz), CRISPick, or CRISPOR."
        ),
        "guides": selected,
        "artifacts": saved,
        "summary": (
            f"Scanned {len(seq)} bp for {cas} ({spec['pam']}): found {len(candidates)} candidate site(s), "
            f"returning top {len(selected)}."
        ),
    }
    if events:
        out["_artifact_events"] = events
    return out


# ---------------------------------------------------------------------------
# Off-target plan generator (ported from off_target.py / off_target_constant.py)
# ---------------------------------------------------------------------------
_CRISPRITZ_PAM_META = {
    "SpCas9": ("NGG", 3, "3prime"),
    "SaCas9": ("NNGRRT", 6, "3prime"),
    "enCas12a": ("TTTV", 4, "5prime"),
    "SpRYCas9": ("NRN", 3, "3prime"),
}


def crispr_off_target_plan(ctx: ToolContext, args: dict) -> dict:
    raw_guides = args.get("guides")
    if isinstance(raw_guides, str):
        raw_guides = [g.strip() for g in re.split(r"[\s,;]+", raw_guides) if g.strip()]
    if not isinstance(raw_guides, list) or not raw_guides:
        raise ToolError('Pass "guides" (a non-empty list of 17–25 nt sgRNA spacer sequences without PAM).')

    cleaned_guides: list[str] = []
    for g in raw_guides[:50]:
        s = re.sub(r"[^ACGTUacgtu]", "", str(g or "")).upper().replace("U", "T")
        if not 17 <= len(s) <= 25:
            raise ToolError(f"Guide '{g}' has length {len(s)} nt (expected 17–25 nt spacer without PAM).")
        cleaned_guides.append(s)

    cas = _normalise_cas(args.get("cas_system") or "SpCas9")
    if cas not in _CRISPRITZ_PAM_META:
        raise ToolError("Supported Cas systems for CRISPRitz plan: SpCas9, SaCas9, enCas12a, SpRYCas9.")

    search_mode = str(args.get("search_mode") or "mismatch_only").strip().lower()
    if search_mode not in ("mismatch_only", "mismatch_bulges"):
        raise ToolError('search_mode must be "mismatch_only" or "mismatch_bulges".')

    mismatches = _bounded_int(args.get("mismatches"), 3, minimum=0, maximum=6)
    dna_bulges = _bounded_int(args.get("dna_bulges"), 1, minimum=0, maximum=3)
    rna_bulges = _bounded_int(args.get("rna_bulges"), 1, minimum=0, maximum=3)
    genome = re.sub(r"[^A-Za-z0-9_.-]", "", str(args.get("genome_name") or "hg38")) or "hg38"

    pam_motif, pam_len, side = _CRISPRITZ_PAM_META[cas]
    spacer_n = len(cleaned_guides[0])
    if side == "5prime":
        pam_line = f"{pam_motif}{'N' * spacer_n} {pam_len}"
    else:
        pam_line = f"{'N' * spacer_n}{pam_motif} {pam_len}"

    pad = "N" * pam_len
    guides_lines = [(pad + g) if side == "5prime" else (g + pad) for g in cleaned_guides]
    guides_file_content = "\n".join(guides_lines) + "\n"
    pam_file_content = pam_line + "\n"

    ref_dir = f"genomes/{genome}"
    pam_file = f"pam_{cas.lower()}.txt"
    guides_file = "guides.txt"
    bed_file = f"annotations/{genome}_annotations.bed"
    out_prefix = f"crispritz_{genome}_{cas.lower()}"

    commands: list[dict] = []
    if search_mode == "mismatch_bulges":
        bmax = max(dna_bulges, rna_bulges, 1)
        commands.append({
            "step": "1. Pre-index reference genome (required for bulge search)",
            "command": (
                f"docker run -v ${{PWD}}:/DATA -w /DATA -i pinellolab/crispritz "
                f"crispritz.py index-genome {genome} {ref_dir} {pam_file} -bMax {bmax}"
            ),
        })
        commands.append({
            "step": "2. Search off-targets (mismatches + DNA/RNA bulges)",
            "command": (
                f"docker run -v ${{PWD}}:/DATA -w /DATA -i pinellolab/crispritz "
                f"crispritz.py search genome_library/{genome}_{bmax}b_{cas} {pam_file} {guides_file} {out_prefix} "
                f"-index -mm {mismatches} -bDNA {dna_bulges} -bRNA {rna_bulges} -t -scores {ref_dir}"
            ),
        })
    else:
        commands.append({
            "step": "1. Search off-targets (mismatches only)",
            "command": (
                f"docker run -v ${{PWD}}:/DATA -w /DATA -i pinellolab/crispritz "
                f"crispritz.py search {ref_dir} {pam_file} {guides_file} {out_prefix} "
                f"-mm {mismatches} -t -scores {ref_dir}"
            ),
        })

    step_offset = len(commands)
    commands.append({
        "step": f"{step_offset + 1}. Annotate off-target sites",
        "command": (
            f"docker run -v ${{PWD}}:/DATA -w /DATA -i pinellolab/crispritz "
            f"crispritz.py annotate-results {out_prefix}.targets.txt {bed_file} {out_prefix}_annotated"
        ),
    })
    commands.append({
        "step": f"{step_offset + 2}. Generate summary report (per guide)",
        "command": (
            f"docker run -v ${{PWD}}:/DATA -w /DATA -i pinellolab/crispritz "
            f"crispritz.py generate-report {guides_lines[0]} -mm {mismatches} "
            f"-annotation {out_prefix}_annotated.Annotation.summary.txt "
            f"-extprofile {out_prefix}.extended_profile.xls -gecko"
        ),
    })

    md = [
        f"# CRISPRitz Off-Target Plan ({cas}, {genome}, {search_mode})",
        "",
        "Reference: Cancellieri et al., *Bioinformatics* 2020 — https://github.com/pinellolab/CRISPRitz",
        "",
        "## Required input files",
        f"- `{ref_dir}/`: target genome FASTA split into per-chromosome `.fa` files",
        f"- `{bed_file}`: genomic annotations in BED format",
        f"- `{pam_file}`:",
        "```text",
        pam_file_content.rstrip("\n"),
        "```",
        f"- `{guides_file}` ({len(cleaned_guides)} guide(s)):",
        "```text",
        guides_file_content.rstrip("\n"),
        "```",
        "",
        "## Execution commands",
    ]
    for item in commands:
        md.extend(["", f"### {item['step']}", "```bash", item["command"], "```"])
    md_text = "\n".join(md) + "\n"

    save_art = True if args.get("save_artifact") is None else bool(args.get("save_artifact"))
    saved: list[dict] = []
    events: list[dict] = []
    if save_art and not (ctx.extras or {}).get("subagent") and ctx.db is not None and ctx.chat_id is not None:
        item_md, ev_md = new_artifact(
            ctx, kind="markdown",
            title=f"CRISPRitz Off-Target Plan · {cas} ({genome})"[:160],
            content=md_text,
            note=f"{len(cleaned_guides)} guide(s), {search_mode}, mm={mismatches}",
        )
        saved.append({"uid": item_md["uid"], "kind": "markdown", "title": item_md["title"]})
        events.append(ev_md)

    out = {
        "ok": True,
        "cas_system": cas,
        "genome": genome,
        "search_mode": search_mode,
        "mismatches": mismatches,
        "dna_bulges": dna_bulges if search_mode == "mismatch_bulges" else 0,
        "rna_bulges": rna_bulges if search_mode == "mismatch_bulges" else 0,
        "pam_file": {"filename": pam_file, "content": pam_file_content},
        "guides_file": {"filename": guides_file, "content": guides_file_content},
        "commands": commands,
        "artifacts": saved,
        "citation": "Cancellieri et al., Bioinformatics 2020 (https://github.com/pinellolab/CRISPRitz)",
        "summary": (
            f"Prepared CRISPRitz {search_mode} off-target plan for {len(cleaned_guides)} {cas} guide(s) "
            f"against {genome} (up to {mismatches} mismatches)."
        ),
    }
    if events:
        out["_artifact_events"] = events
    return out


# ---------------------------------------------------------------------------
# ToolSpec catalog (pack: crispr)
# ---------------------------------------------------------------------------
CRISPR_SPECS: list[ToolSpec] = [
    ToolSpec(
        "crispr_safety_check",
        "Screen a CRISPR/gene-editing request for biosafety and privacy risks before designing guides "
        "(blocks human germline/embryo editing, gene drives, human cloning/enhancement, gene doping and "
        "high-consequence viral pathogens; flags human heritable-editing ethics confirmation and raw >=20 nt "
        "sequence HIPAA notices).",
        _schema({"request": {"type": "string", "description": "The user's editing goal, target organism/gene, or sequence."}},
                required=["request"]),
        crispr_safety_check,
        category="CRISPR",
        tags=("pack:crispr", "safety"),
    ),
    ToolSpec(
        "crispr_select_cas_system",
        "Compare and recommend a CRISPR/Cas system (SpCas9, enCas12a, SaCas9, SpRYCas9) based on editing modality "
        "(knockout, base_editing, prime_editing, crispri, crispra), delivery vector (e.g. AAV), multiplexing, "
        "specificity and PAM flexibility, with literature citations.",
        _schema({
            "modality": {"type": "string", "enum": ["knockout", "base_editing", "prime_editing", "crispri", "crispra"],
                         "description": "Gene-editing modality (default knockout)."},
            "delivery": {"type": "string", "description": "Delivery vector/method (e.g. aav, lentivirus, rnp, plasmid, lnp)."},
            "multiplex": {"type": "boolean", "description": "True if editing multiple genes/loci simultaneously."},
            "high_specificity": {"type": "boolean", "description": "True if minimizing off-targets is a top priority."},
            "broad_pam": {"type": "boolean", "description": "True if canonical NGG/NNGRRT PAMs are unavailable."},
            "species": {"type": "string", "description": "Target species (e.g. human, mouse)."},
            "goal": {"type": "string", "description": "Free-text description of the experiment/tissue/constraints."},
        }),
        crispr_select_cas_system,
        category="CRISPR",
        tags=("pack:crispr",),
    ),
    ToolSpec(
        "crispr_list_libraries",
        "List locally installed precomputed CRISPick-format sgRNA knockout libraries (Cas system, species, gene count, "
        "sample genes, and the drop-in folder for full genome-wide TSV/SQLite tables).",
        _schema({}),
        crispr_list_libraries,
        category="CRISPR",
        tags=("pack:crispr",),
    ),
    ToolSpec(
        "crispr_design_sgrna",
        "Query precomputed CRISPick-format knockout sgRNA libraries by gene symbol, species (human/mouse) and Cas "
        "system (SpCas9, SaCas9, enCas12a) with optional exon, cut-position and strand filters. Saves CSV and FASTA "
        "artifacts. If a gene is absent from the local table, returns fallback guidance and suggests crispr_scan_pams.",
        _schema({
            "gene": {"type": "string", "description": "Target gene symbol (e.g. TSPAN6, DPM1, TP53)."},
            "species": {"type": "string", "enum": ["human", "mouse"], "description": "Target species (default human)."},
            "cas_system": {"type": "string", "enum": ["SpCas9", "SaCas9", "enCas12a"],
                           "description": "Cas nuclease library (default SpCas9)."},
            "exons": {"type": "array", "items": {"type": "integer"}, "description": "Restrict to specific exon numbers."},
            "exon_min": {"type": "integer", "description": "Minimum exon number (inclusive)."},
            "exon_max": {"type": "integer", "description": "Maximum exon number (inclusive)."},
            "cut_pos_min": {"type": "integer", "description": "Minimum 1-based genomic cut position."},
            "cut_pos_max": {"type": "integer", "description": "Maximum 1-based genomic cut position."},
            "strand": {"type": "string", "enum": ["+", "-"], "description": "Restrict to + or - strand."},
            "sort_by": {"type": "string",
                        "enum": ["combined_rank", "on_target_rank", "off_target_rank", "efficacy_score", "exon_number", "cut_position"],
                        "description": "Ranking column (default combined_rank)."},
            "ascending": {"type": "boolean", "description": "Override sort direction."},
            "top_n": {"type": "integer", "description": "Number of sgRNAs to return (1–50, default 4)."},
            "save_artifact": {"type": "boolean", "description": "Save CSV and FASTA artifacts (default true)."},
        }, required=["gene"]),
        crispr_design_sgrna,
        category="CRISPR",
        tags=("pack:crispr",),
    ),
    ToolSpec(
        "crispr_scan_pams",
        "Scan any raw DNA/FASTA sequence (or a workspace FASTA file) on both + and - strands for SpCas9 (NGG), "
        "SaCas9 (NNGRRT), enCas12a (TTTV) or SpRYCas9 (NRN/NYN) PAM sites. Computes GC%, flags Pol III poly-T "
        "terminators and homopolymers, ranks candidates heuristically, and saves CSV + FASTA artifacts.",
        _schema({
            "sequence": {"type": "string", "description": "Raw DNA or FASTA sequence (25–100,000 bp)."},
            "workspace_path": {"type": "string", "description": "Relative path to a FASTA/text file in the Copilot workspace."},
            "cas_system": {"type": "string", "enum": ["SpCas9", "SaCas9", "enCas12a", "SpRYCas9"],
                           "description": "Cas nuclease PAM rule (default SpCas9)."},
            "label": {"type": "string", "description": "Short target label for artifact titles and FASTA headers."},
            "avoid_poly_t": {"type": "boolean", "description": "Exclude guides containing Pol III terminator TTTT (default true)."},
            "top_n": {"type": "integer", "description": "Number of top candidates to return (1–100, default 12)."},
            "save_artifact": {"type": "boolean", "description": "Save CSV and FASTA artifacts (default true)."},
        }),
        crispr_scan_pams,
        category="CRISPR",
        tags=("pack:crispr",),
    ),
    ToolSpec(
        "crispr_off_target_plan",
        "Prepare a CRISPRitz genome-wide off-target analysis plan (Cancellieri et al., Bioinformatics 2020) for one "
        "or more sgRNA spacers: generates exact PAM and guide input files plus Docker commands for mismatch-only or "
        "mismatch+bulge searches, and saves a Markdown protocol artifact.",
        _schema({
            "guides": {"type": "array", "items": {"type": "string"},
                       "description": "List of 20–23 nt sgRNA spacer sequences (without PAM)."},
            "cas_system": {"type": "string", "enum": ["SpCas9", "SaCas9", "enCas12a", "SpRYCas9"],
                           "description": "Cas system (default SpCas9)."},
            "search_mode": {"type": "string", "enum": ["mismatch_only", "mismatch_bulges"],
                            "description": "CRISPRitz mode (default mismatch_only)."},
            "mismatches": {"type": "integer", "description": "Maximum mismatches (0–6, default 3)."},
            "dna_bulges": {"type": "integer", "description": "Max DNA bulge size for mismatch_bulges (0–3, default 1)."},
            "rna_bulges": {"type": "integer", "description": "Max RNA bulge size for mismatch_bulges (0–3, default 1)."},
            "genome_name": {"type": "string", "description": "Reference genome label (e.g. hg38, mm10; default hg38)."},
            "save_artifact": {"type": "boolean", "description": "Save Markdown protocol artifact (default true)."},
        }, required=["guides"]),
        crispr_off_target_plan,
        category="CRISPR",
        tags=("pack:crispr",),
    ),
]
