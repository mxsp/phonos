"""AlphaGenome regulatory genomics worker (Google DeepMind API & self-hosted container).

Aligned with the official AlphaGenome User Guides
(https://www.alphagenomedocs.com/user_guides/index.html) and supports both
AlphaGenome v1 and AlphaGenome v2 clients plus self-hosted Model Library containers.

Supported analysis modes:
- ``sequence``: Custom or synthetic DNA prediction (auto-padded to 16 kb–1 Mb).
- ``interval``: Endogenous reference genomic interval prediction (+ optional ``score_interval``).
- ``variant``: Paired reference vs alternate tracks (with indel alignment and zoomed
  variant window) + official quantitative ``score_variant`` tidy scores.
- ``score_variant``: Fast quantitative variant scoring (single or multi-line batch
  via ``score_variant`` / ``score_variants`` and ``variant_scorers.tidy_scores``).
- ``ism``: In silico mutagenesis (``score_ism_variants`` + ``ism.ism_matrix`` 4xL
  nucleotide contribution matrix).
- ``gradients`` (AlphaGenome v2): Enhancer-to-gene input gradients centered on a
  target Ensembl gene's median TSS (``predict_interval_gradients``).
"""
from __future__ import annotations

import base64
import csv
import importlib
import io
import json
import logging
import math
import os
import re
import subprocess
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

import requests

try:
    from production.alphagenome_key import ALPHAGENOME_API_KEY
except ImportError:
    from alphagenome_key import ALPHAGENOME_API_KEY  # type: ignore

try:
    from production.nim_endpoints import post_read_timeout as _read_timeout
except ImportError:
    try:
        from nim_endpoints import post_read_timeout as _read_timeout  # type: ignore
    except ImportError:
        def _read_timeout(_url: str, cloud_seconds: int) -> int:
            return int(cloud_seconds)

logger = logging.getLogger(__name__)
_INSTALL_LOCK = threading.Lock()


def _import_dna_client_and_genome(api_version: str = "v1") -> Tuple[Any, Any]:
    """Import ``(dna_client, genome)`` for v1 or v2 across alphagenome 2.x and 0.x/1.x."""
    from alphagenome.data import genome  # type: ignore

    ver = str(api_version or "v1").strip().lower()
    if ver == "v2":
        from alphagenome.models.v2 import dna_client  # type: ignore
        return dna_client, genome

    try:
        from alphagenome.models.v1 import dna_client  # type: ignore
    except ImportError:
        from alphagenome.models import dna_client  # type: ignore
    return dna_client, genome


def _import_scorers(api_version: str = "v1") -> Tuple[Any, Any, Any]:
    """Import ``(variant_scorers, interval_scorers, ism_mod)`` for the given API version."""
    ver = str(api_version or "v1").strip().lower()
    ism_mod = None
    try:
        from alphagenome.interpretation import ism as ism_mod  # type: ignore
    except ImportError:
        ism_mod = None

    if ver == "v2":
        from alphagenome.models.v2 import interval_scorers, variant_scorers  # type: ignore
        return variant_scorers, interval_scorers, ism_mod

    try:
        from alphagenome.models.v1 import interval_scorers, variant_scorers  # type: ignore
    except ImportError:
        from alphagenome.models import variant_scorers  # type: ignore
        try:
            from alphagenome.models import interval_scorers  # type: ignore
        except ImportError:
            interval_scorers = None
    return variant_scorers, interval_scorers, ism_mod


def ensure_alphagenome_client(*, auto_install: bool = True, api_version: str = "v1") -> Tuple[Any, Any]:
    """Import ``(dna_client, genome)`` from ``alphagenome``, auto-installing via pip if absent.

    Disabled when ``PHONOS_AUTO_INSTALL=0`` (or in a frozen standalone binary).
    """
    try:
        return _import_dna_client_and_genome(api_version=api_version)
    except ImportError as first_err:
        env_flag = (os.environ.get("PHONOS_AUTO_INSTALL", "1") or "1").strip().lower()
        allow = auto_install and not getattr(sys, "frozen", False) and env_flag not in ("0", "false", "no", "off")
        if not allow:
            raise RuntimeError(
                "The official `alphagenome` Python client is not installed on this Phonos server. "
                "Install it with `pip install alphagenome` (https://github.com/google-deepmind/alphagenome) "
                "or route AlphaGenome to a self-hosted Model Library container."
            ) from first_err

    with _INSTALL_LOCK:
        try:
            importlib.invalidate_caches()
            return _import_dna_client_and_genome(api_version=api_version)
        except ImportError:
            pass

        logger.info("`alphagenome` Python client not found; auto-installing into %s ...", sys.prefix)
        try:
            proc = subprocess.run(
                [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "alphagenome"],
                capture_output=True,
                text=True,
                timeout=600,
                check=False,
            )
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(
                f"Failed to auto-install `alphagenome` ({exc}). Run `{sys.executable} -m pip install alphagenome` manually."
            ) from exc

        if proc.returncode != 0:
            tail = (proc.stderr or proc.stdout or "").strip()[-400:]
            raise RuntimeError(
                f"Auto-install of `alphagenome` failed (exit {proc.returncode}): {tail}. "
                f"Run `{sys.executable} -m pip install alphagenome` manually or deploy the self-hosted container."
            )

        importlib.invalidate_caches()
        try:
            dna_client, genome = _import_dna_client_and_genome(api_version=api_version)
            logger.info("Auto-installed `alphagenome` Python client successfully.")
            return dna_client, genome
        except ImportError as exc:
            raise RuntimeError(
                f"`alphagenome` installed but could not be imported: {exc}"
            ) from exc


DEFAULT_ALPHAGENOME_API_URL = "https://gdmscience.googleapis.com"
DEFAULT_ALPHAGENOME_PATH = "/biology/deepmind/alphagenome/predict"

VALID_SEQUENCE_LENGTHS: Tuple[int, ...] = (16384, 131072, 524288, 1048576)

V1_OUTPUT_TYPES: Tuple[str, ...] = (
    "ATAC",
    "CAGE",
    "DNASE",
    "RNA_SEQ",
    "CHIP_HISTONE",
    "CHIP_TF",
    "SPLICE_SITES",
    "SPLICE_SITE_USAGE",
    "SPLICE_JUNCTIONS",
    "CONTACT_MAPS",
    "PROCAP",
)

V2_ONLY_OUTPUT_TYPES: Tuple[str, ...] = (
    "METHYLATION",
    "SC_GENE_EXPRESSION",
    "SC_ATAC",
    "SC_GENE_EXPRESSION_DENOISED",
    "CELL_EMBEDDINGS",
)

V2_OUTPUT_TYPES: Tuple[str, ...] = tuple(
    o for o in V1_OUTPUT_TYPES if o != "PROCAP"
) + V2_ONLY_OUTPUT_TYPES

# Output types that are *derived* from a predicted track rather than predicted directly
# (the AlphaGenome Atlas lists 12 output types; Polyadenylation is scored from RNA-seq).
DERIVED_OUTPUT_TYPES: Tuple[str, ...] = ("POLYADENYLATION",)

SUPPORTED_OUTPUT_TYPES: Tuple[str, ...] = V1_OUTPUT_TYPES + V2_ONLY_OUTPUT_TYPES + DERIVED_OUTPUT_TYPES

SUPPORTED_MODES: Tuple[str, ...] = (
    "sequence",
    "interval",
    "variant",
    "score_variant",
    "ism",
    "gradients",
)

SUPPORTED_VARIANT_SCORER_KEYS: Tuple[str, ...] = (
    "RNA_SEQ",
    "RNA_SEQ_ACTIVE",
    "ATAC",
    "ATAC_ACTIVE",
    "DNASE",
    "DNASE_ACTIVE",
    "CAGE",
    "CAGE_ACTIVE",
    "PROCAP",
    "PROCAP_ACTIVE",
    "CHIP_TF",
    "CHIP_TF_ACTIVE",
    "CHIP_HISTONE",
    "CHIP_HISTONE_ACTIVE",
    "SPLICE_SITES",
    "SPLICE_SITE_USAGE",
    "SPLICE_JUNCTIONS",
    "POLYADENYLATION",
    "CONTACT_MAPS",
    "METHYLATION",
    "SC_GENE_EXPRESSION",
    "SC_GENE_EXPRESSION_ACTIVE",
    "SC_GENE_EXPRESSION_DENOISED",
    "SC_ATAC",
    "SC_ATAC_ACTIVE",
)

CURATED_ONTOLOGY_PRESETS: List[Dict[str, str]] = [
    {"curie": "UBERON:0001157", "label": "Transverse colon (GTEx)"},
    {"curie": "UBERON:0002048", "label": "Lung"},
    {"curie": "UBERON:0002107", "label": "Liver"},
    {"curie": "UBERON:0000955", "label": "Brain"},
    {"curie": "UBERON:0000948", "label": "Heart"},
    {"curie": "EFO:0002067", "label": "K562 erythroleukemia cells"},
    {"curie": "EFO:0001187", "label": "HepG2 hepatoblastoma cells"},
    {"curie": "EFO:0002784", "label": "GM12878 lymphoblastoid cells"},
    {"curie": "UBERON:0000178_CL:0001054", "label": "Blood CD14+ monocytes (v2 condition)"},
]

SUPPORTED_ORGANISMS = {
    "HOMO_SAPIENS": "HOMO_SAPIENS",
    "HUMAN": "HOMO_SAPIENS",
    "HG38": "HOMO_SAPIENS",
    "MUS_MUSCULUS": "MUS_MUSCULUS",
    "MOUSE": "MUS_MUSCULUS",
    "MM10": "MUS_MUSCULUS",
}

ALPHAGENOME_LINKS: Dict[str, str] = {
    "api_portal": "https://deepmind.google.com/science/alphagenome",
    "docs": "https://www.alphagenomedocs.com/",
    "user_guides": "https://www.alphagenomedocs.com/user_guides/index.html",
    "client_repo": "https://github.com/google-deepmind/alphagenome",
    "research_repo": "https://github.com/google-deepmind/alphagenome_research",
    "weights_hf": "https://huggingface.co/google/alphagenome-all-folds",
    "terms": "https://deepmind.google.com/science/alphagenome/model-terms",
    "paper": "https://doi.org/10.1038/s41586-025-10014-0",
}

_INTERVAL_STR_RE = re.compile(
    r"^\s*([A-Za-z0-9_.-]+)\s*:\s*([\d,]+)\s*[-–]\s*([\d,]+)(?:\s*:\s*([+.\-]))?\s*$"
)
_VARIANT_COLON_RE = re.compile(
    r"^\s*([A-Za-z0-9_.-]+)\s*[:\-]\s*([\d,]+)\s*[:\-]\s*([ACGTNacgtn]+)\s*(?:>|[:\-/])\s*([ACGTNacgtn]+)\s*$"
)
_VARIANT_VCF_RE = re.compile(
    r"^\s*([A-Za-z0-9_.-]+)\s+([\d,]+)\s+(?:\S+\s+)?([ACGTNacgtn]+)\s+([ACGTNacgtn]+)\s*$"
)


def is_google_alphagenome_url(url: str) -> bool:
    """True only for Google's hosted AlphaGenome API host — never send the key anywhere else."""
    try:
        host = (urlparse((url or "").strip()).hostname or "").lower()
    except ValueError:
        return False
    return host == "gdmscience.googleapis.com" or host.endswith(".googleapis.com")


def resolve_alphagenome_url() -> str:
    """Resolve the effective AlphaGenome endpoint: env -> admin override -> Google DeepMind API.

    Unlike NVIDIA NIM models, the NVIDIA NIM base URL must NEVER hijack AlphaGenome.
    """
    env_url = (os.environ.get("ALPHAGENOME_API_URL") or "").strip()
    if env_url:
        return env_url
    try:
        try:
            from production import nim_endpoints
        except ImportError:
            import nim_endpoints  # type: ignore

        overrides, _base = nim_endpoints._load()  # noqa: SLF001
        override = (overrides or {}).get("alphagenome") or ""
        if override.strip():
            return override.strip()
    except Exception:  # noqa: BLE001
        pass
    return DEFAULT_ALPHAGENOME_API_URL


def clean_dna_sequence(raw: str) -> str:
    """Strip FASTA headers and whitespace, returning uppercase DNA characters."""
    lines = [ln.strip() for ln in (raw or "").splitlines() if ln.strip() and not ln.strip().startswith(">")]
    return re.sub(r"\s+", "", "".join(lines)).upper()


def select_sequence_length(seq_len: int, requested: Any = None) -> int:
    """Choose a valid AlphaGenome window length (16kb / 100kb / 500kb / 1Mb)."""
    req_int: Optional[int] = None
    if requested not in (None, ""):
        try:
            req_int = int(str(requested).strip())
        except (TypeError, ValueError):
            req_int = None
    if req_int in VALID_SEQUENCE_LENGTHS and req_int >= seq_len:
        return req_int
    for candidate in VALID_SEQUENCE_LENGTHS:
        if candidate >= seq_len:
            return candidate
    raise ValueError(
        f"DNA sequence length {seq_len:,} exceeds AlphaGenome maximum context window ({VALID_SEQUENCE_LENGTHS[-1]:,} bp)."
    )


def pad_dna_sequence(sequence: str, requested_length: Any = None) -> Tuple[str, int, int]:
    """Validate and center-pad a DNA sequence with ``N`` to a valid AlphaGenome length."""
    cleaned = clean_dna_sequence(sequence)
    if not cleaned:
        raise ValueError("A DNA sequence (A/C/G/T/N) is required for sequence prediction mode.")
    invalid = sorted(set(cleaned) - set("ACGTN"))
    if invalid:
        raise ValueError(f"Invalid DNA characters for AlphaGenome: {', '.join(invalid)}. Allowed: A, C, G, T, N.")
    target_len = select_sequence_length(len(cleaned), requested_length)
    padded = cleaned.center(target_len, "N") if len(cleaned) < target_len else cleaned
    return padded, len(cleaned), target_len


def pad_dna_sequence_pair(ref_sequence: str, alt_sequence: str, requested_length: Any = None) -> Tuple[str, str, int, int, int]:
    """Pad a REF/ALT custom sequence pair to the same window, keeping both left-aligned.

    Both sequences start at the same offset inside the window (so an indel shifts only the
    downstream bases, as in a real variant), and the window is the smallest valid AlphaGenome
    length that fits the longer of the two (or ``requested_length`` when it is large enough).
    Returns ``(ref_padded, alt_padded, ref_len, alt_len, window_len)``.
    """
    ref = clean_dna_sequence(ref_sequence)
    alt = clean_dna_sequence(alt_sequence)
    if not ref:
        raise ValueError("A reference DNA sequence (A/C/G/T/N) is required for sequence prediction mode.")
    if not alt:
        raise ValueError("An alternative DNA sequence (A/C/G/T/N) is required for REF vs ALT comparison.")
    for label, seq in (("reference", ref), ("alternative", alt)):
        invalid = sorted(set(seq) - set("ACGTN"))
        if invalid:
            raise ValueError(
                f"Invalid DNA characters in the {label} sequence: {', '.join(invalid)}. Allowed: A, C, G, T, N."
            )
    window = select_sequence_length(max(len(ref), len(alt)), requested_length)
    offset = (window - len(ref)) // 2
    ref_p = "N" * offset + ref + "N" * (window - offset - len(ref))
    alt_p = "N" * offset + alt + "N" * (window - offset - len(alt))
    return ref_p, alt_p, len(ref), len(alt), window


def summarize_sequence_pair_difference(ref_sequence: str, alt_sequence: str, *, max_listed: int = 25) -> Dict[str, Any]:
    """Describe how a custom ALT sequence differs from the REF sequence (SNVs, indel, identical)."""
    ref = clean_dna_sequence(ref_sequence)
    alt = clean_dna_sequence(alt_sequence)
    out: Dict[str, Any] = {
        "reference_length": len(ref),
        "alternate_length": len(alt),
        "length_delta": len(alt) - len(ref),
    }
    if ref == alt:
        out["kind"] = "identical"
        out["substitutions"] = []
        out["substitution_count"] = 0
        return out
    if len(ref) == len(alt):
        diffs = [(i + 1, r, a) for i, (r, a) in enumerate(zip(ref, alt)) if r != a]
        out["kind"] = "substitutions"
        out["substitution_count"] = len(diffs)
        out["substitutions"] = [
            {"position": pos, "reference": r, "alternate": a} for pos, r, a in diffs[:max_listed]
        ]
        return out
    # Different lengths: report the shared prefix/suffix so the indel window is visible.
    prefix = 0
    limit = min(len(ref), len(alt))
    while prefix < limit and ref[prefix] == alt[prefix]:
        prefix += 1
    suffix = 0
    while suffix < limit - prefix and ref[-1 - suffix] == alt[-1 - suffix]:
        suffix += 1
    out["kind"] = "insertion" if len(alt) > len(ref) else "deletion"
    out["substitutions"] = []
    out["substitution_count"] = 0
    out["shared_prefix_bp"] = prefix
    out["shared_suffix_bp"] = suffix
    out["changed_reference_bp"] = len(ref) - prefix - suffix
    out["changed_alternate_bp"] = len(alt) - prefix - suffix
    return out


def normalize_organism(value: Any) -> str:
    raw = str(value or "HOMO_SAPIENS").strip().upper().replace("-", "_").replace(" ", "_")
    if raw not in SUPPORTED_ORGANISMS:
        raise ValueError(f"Unsupported organism '{value}'. Supported: HOMO_SAPIENS (hg38), MUS_MUSCULUS (mm10).")
    return SUPPORTED_ORGANISMS[raw]


def normalize_api_version(
    value: Any,
    *,
    mode: str = "sequence",
    outputs: Sequence[str] = (),
    condition: str = "",
    observed_only: bool = False,
) -> str:
    """Resolve ``v1`` or ``v2`` (auto-selects ``v2`` when v2-only features are requested)."""
    raw = str(value or "auto").strip().lower()
    if raw in ("v1", "1"):
        if mode == "gradients":
            raise ValueError("Enhancer-to-gene gradients mode requires AlphaGenome API v2 (set api_version='v2' or 'auto').")
        bad_v2 = [o for o in outputs if o in V2_ONLY_OUTPUT_TYPES]
        if bad_v2:
            raise ValueError(
                f"Output modalities {', '.join(bad_v2)} require AlphaGenome API v2 (set api_version='v2' or 'auto')."
            )
        return "v1"
    if raw in ("v2", "2"):
        return "v2"
    if raw not in ("auto", ""):
        raise ValueError(f"Unsupported api_version '{value}'. Supported: auto, v1, v2.")
    if (
        mode == "gradients"
        or observed_only
        or any(o in V2_ONLY_OUTPUT_TYPES for o in outputs)
        or ("_" in (condition or "") and ":" in (condition or ""))
    ):
        return "v2"
    return "v1"


def normalize_requested_outputs(value: Any, *, api_version: str = "auto") -> List[str]:
    if value is None or value == "":
        return ["RNA_SEQ", "DNASE"]
    if isinstance(value, str):
        items = [part.strip() for part in re.split(r"[,;\s]+", value) if part.strip()]
    elif isinstance(value, (list, tuple, set)):
        items = [str(part).strip() for part in value if str(part).strip()]
    else:
        raise ValueError("requested_outputs must be a list or comma-separated string of AlphaGenome OutputType names.")
    normalized: List[str] = []
    for item in items:
        key = item.upper().replace("-", "_").replace(" ", "_")
        if key not in SUPPORTED_OUTPUT_TYPES:
            raise ValueError(
                f"Unsupported AlphaGenome output type '{item}'. Supported: {', '.join(SUPPORTED_OUTPUT_TYPES)}."
            )
        if key not in normalized:
            normalized.append(key)
    out = normalized or ["RNA_SEQ", "DNASE"]
    if str(api_version).strip().lower() == "v2":
        # PROCAP is v1-only; drop if mixed or raise cleanly if it's the only requested output
        if out == ["PROCAP"]:
            raise ValueError("PROCAP is only available on AlphaGenome v1 (switch api_version to 'v1' or 'auto').")
        out = [o for o in out if o != "PROCAP"] or ["RNA_SEQ", "DNASE"]
    return out


def normalize_ontology_terms(value: Any) -> Optional[List[str]]:
    if value is None or value == "":
        return None
    if isinstance(value, str):
        terms = [t.strip() for t in re.split(r"[,;\n]+", value) if t.strip()]
    elif isinstance(value, (list, tuple, set)):
        terms = [str(t).strip() for t in value if str(t).strip()]
    else:
        terms = []
    return terms or None


def normalize_strand(value: Any) -> str:
    raw = str(value or "all").strip().lower()
    if raw in ("", "all", "both", "any"):
        return "all"
    if raw in ("+", "pos", "positive", "plus"):
        return "+"
    if raw in ("-", "neg", "negative", "minus"):
        return "-"
    if raw in (".", "unstranded", "none"):
        return "."
    raise ValueError(f"Unsupported strand filter '{value}'. Choose all, +, -, or . (unstranded).")


def parse_interval_string(raw: str) -> Dict[str, Any]:
    """Parse standard AlphaGenome interval notation: ``chr22:35677410-36725986`` or ``chr22:35677410-36725986:+``."""
    m = _INTERVAL_STR_RE.match(str(raw or ""))
    if not m:
        raise ValueError(
            f"Invalid genomic interval '{raw}'. Expected format like 'chr22:35677410-36725986' or 'chr22:35677410-36725986:+'."
        )
    chrom = m.group(1)
    start = int(m.group(2).replace(",", ""))
    end = int(m.group(3).replace(",", ""))
    strand = m.group(4) or "."
    if start < 0 or end <= start:
        raise ValueError(f"Invalid genomic interval '{raw}': end must be greater than start >= 0.")
    return {"chromosome": chrom, "start": start, "end": end, "strand": strand}


def parse_variant_string(raw: str) -> Dict[str, Any]:
    """Parse a variant string in ``chr22:36201698:A>C``, ``chr22-36201698-A-C``, or VCF whitespace format."""
    text = str(raw or "").strip()
    m = _VARIANT_COLON_RE.match(text) or _VARIANT_VCF_RE.match(text)
    if not m:
        raise ValueError(
            f"Invalid variant '{raw}'. Expected format like 'chr22:36201698:A>C' (or 'chr22-36201698-A-C')."
        )
    chrom = m.group(1)
    pos = int(m.group(2).replace(",", ""))
    ref_b = m.group(3).upper()
    alt_b = m.group(4).upper()
    if pos < 1:
        raise ValueError(f"Invalid variant '{raw}': 1-based position must be >= 1.")
    return {
        "chromosome": chrom,
        "position": pos,
        "reference_bases": ref_b,
        "alternate_bases": alt_b,
        "label": f"{chrom}:{pos}:{ref_b}>{alt_b}",
    }


def parse_variants_input(
    *,
    variant_str: str = "",
    chromosome: str = "",
    variant_position: Any = None,
    reference_bases: str = "",
    alternate_bases: str = "",
) -> List[Dict[str, Any]]:
    """Parse one or more variants from ``variant_str`` (newline/semicolon separated) or discrete fields."""
    variants: List[Dict[str, Any]] = []
    if (variant_str or "").strip():
        for line in re.split(r"[\r\n;]+", variant_str):
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            variants.append(parse_variant_string(s))
        if variants:
            return variants

    if variant_position not in (None, ""):
        chrom = (chromosome or "").strip()
        if not chrom:
            raise ValueError("chromosome (e.g. 'chr22') or variant_str (e.g. 'chr22:36201698:A>C') is required.")
        vpos = int(str(variant_position).replace(",", "").strip())
        ref_b = (reference_bases or "").strip().upper()
        alt_b = (alternate_bases or "").strip().upper()
        if not ref_b or not alt_b:
            raise ValueError("reference_bases and alternate_bases are required for variant mode.")
        if set(ref_b) - set("ACGTN") or set(alt_b) - set("ACGTN"):
            raise ValueError("reference_bases and alternate_bases must contain only A, C, G, T, N.")
        variants.append({
            "chromosome": chrom,
            "position": vpos,
            "reference_bases": ref_b,
            "alternate_bases": alt_b,
            "label": f"{chrom}:{vpos}:{ref_b}>{alt_b}",
        })
    return variants


def _safe_float(val: Any) -> Optional[float]:
    try:
        out = float(val)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _to_float_ndarray(values: Any) -> Tuple[Any, Tuple[int, ...]]:
    """Convert TrackData / matrix values to numpy array (or nested lists if numpy absent)."""
    try:
        import numpy as np  # type: ignore

        arr = np.asarray(values, dtype=float)
        return arr, tuple(int(x) for x in arr.shape)
    except Exception:  # noqa: BLE001
        if isinstance(values, list):
            if not values:
                return [], (0,)
            if isinstance(values[0], (int, float)):
                return [[float(x)] for x in values], (len(values),)
            if isinstance(values[0], list):
                rows = [[float(x) for x in row] for row in values]
                return rows, (len(rows), len(rows[0]) if rows else 0)
        return [], ()


def _to_2d_float_matrix(values: Any) -> Tuple[Any, Tuple[int, ...]]:
    """Return a 2D (L, C) float representation and the original shape."""
    arr, shape = _to_float_ndarray(values)
    try:
        import numpy as np  # type: ignore

        if isinstance(arr, np.ndarray):
            if arr.ndim == 1:
                arr = arr[:, None]
            elif arr.ndim > 2:
                arr = arr.reshape(-1, arr.shape[-1])
            return arr, shape
    except Exception:  # noqa: BLE001
        pass
    return arr, shape


def _downsample_1d(col: Any, bins: int) -> List[float]:
    try:
        import numpy as np  # type: ignore

        if isinstance(col, np.ndarray):
            n = len(col)
            if n == 0 or bins <= 0:
                return []
            b = min(bins, n)
            edges = np.linspace(0, n, b + 1, dtype=int)
            out: List[float] = []
            for i in range(b):
                s = col[edges[i]:max(edges[i] + 1, edges[i + 1])]
                out.append(round(float(np.nanmean(s)) if len(s) else 0.0, 5))
            return out
    except Exception:  # noqa: BLE001
        pass
    if isinstance(col, list) and col:
        n = len(col)
        b = min(bins, n)
        return [
            round(
                sum(col[i * n // b:max(i * n // b + 1, (i + 1) * n // b)])
                / max(1, len(col[i * n // b:max(i * n // b + 1, (i + 1) * n // b)])),
                5,
            )
            for i in range(b)
        ]
    return []


def _downsample_2d(mat2d: Any, size: int = 48) -> List[List[float]]:
    """Block-average a 2D contact map (L, L) down to (size, size) for interactive heatmap rendering."""
    try:
        import numpy as np  # type: ignore

        arr = np.asarray(mat2d, dtype=float)
        if arr.ndim != 2 or arr.shape[0] == 0 or arr.shape[1] == 0:
            return []
        r, c = arr.shape
        tr = min(size, r)
        tc = min(size, c)
        r_edges = np.linspace(0, r, tr + 1, dtype=int)
        c_edges = np.linspace(0, c, tc + 1, dtype=int)
        out = []
        for i in range(tr):
            row = []
            r0, r1 = int(r_edges[i]), max(int(r_edges[i]) + 1, int(r_edges[i + 1]))
            for j in range(tc):
                c0, c1 = int(c_edges[j]), max(int(c_edges[j]) + 1, int(c_edges[j + 1]))
                val = float(np.nanmean(arr[r0:r1, c0:c1]))
                row.append(round(val if math.isfinite(val) else 0.0, 4))
            out.append(row)
        return out
    except Exception:  # noqa: BLE001
        return []


def _extract_meta_rows(meta_df: Any) -> List[Dict[str, Any]]:
    if meta_df is None:
        return []
    if hasattr(meta_df, "to_dict"):
        try:
            return list(meta_df.to_dict(orient="records"))
        except Exception:  # noqa: BLE001
            return []
    if isinstance(meta_df, list):
        return [dict(r) for r in meta_df if isinstance(r, dict)]
    return []


_TRACK_META_KEYS = (
    "name",
    "strand",
    "ontology_curie",
    "biosample_name",
    "biosample_type",
    "biosample_life_stage",
    "Assay title",
    "transcription_factor",
    "histone_mark",
    "gtex_tissue",
    "imputation_mode",
    "data_source",
)


def _copy_meta_fields(row: Dict[str, Any], target: Dict[str, Any]) -> None:
    for key in _TRACK_META_KEYS:
        if key in row and row[key] is not None:
            val = row[key]
            if isinstance(val, float) and math.isnan(val):
                continue
            s = str(val).strip()
            if s and s.lower() != "nan":
                target[key] = s


def _summarize_junction_data(
    jdata: Any,
    *,
    alt_jdata: Any = None,
    max_junctions: int = 80,
) -> Dict[str, Any]:
    """Summarize an AlphaGenome ``JunctionData`` container into splice junction arcs."""
    if isinstance(jdata, dict):
        return jdata
    junctions = getattr(jdata, "junctions", None)
    values = getattr(jdata, "values", None)
    meta_rows = _extract_meta_rows(getattr(jdata, "metadata", None))
    mat, shape = _to_2d_float_matrix(values)
    alt_mat = None
    if alt_jdata is not None:
        alt_mat, _ = _to_2d_float_matrix(getattr(alt_jdata, "values", None))

    n_junc = len(junctions) if junctions is not None else (int(shape[0]) if shape else 0)
    n_tracks = int(shape[-1]) if len(shape) >= 2 else 0

    try:
        import numpy as np  # type: ignore

        is_np = isinstance(mat, np.ndarray)
    except Exception:  # noqa: BLE001
        is_np = False

    rows: List[Dict[str, Any]] = []
    for i in range(n_junc):
        j_obj = junctions[i]
        chrom = str(getattr(j_obj, "chromosome", "") or "")
        start = int(getattr(j_obj, "start", 0))
        end = int(getattr(j_obj, "end", 0))
        strand = str(getattr(j_obj, "strand", ".") or ".")
        ref_score = 0.0
        best_track_idx = 0
        if is_np and mat.size > 0 and i < mat.shape[0]:
            row_vals = mat[i]
            best_track_idx = int(row_vals.argmax()) if row_vals.size else 0
            ref_score = float(row_vals[best_track_idx]) if row_vals.size else 0.0
        alt_score: Optional[float] = None
        delta: Optional[float] = None
        if alt_mat is not None and is_np and getattr(alt_mat, "size", 0) > 0 and i < alt_mat.shape[0]:
            alt_row = alt_mat[i]
            if best_track_idx < alt_row.shape[0]:
                alt_score = float(alt_row[best_track_idx])
                delta = alt_score - ref_score
        entry: Dict[str, Any] = {
            "chromosome": chrom,
            "start": start,
            "end": end,
            "width_bp": max(0, end - start),
            "strand": strand,
            "score": round(ref_score, 6),
        }
        if alt_score is not None:
            entry["ref_score"] = round(ref_score, 6)
            entry["alt_score"] = round(alt_score, 6)
            entry["delta"] = round(delta or 0.0, 6)
        if best_track_idx < len(meta_rows):
            _copy_meta_fields(meta_rows[best_track_idx], entry)
        rows.append(entry)

    if alt_jdata is not None:
        rows.sort(key=lambda r: abs(r.get("delta") or 0.0), reverse=True)
    else:
        rows.sort(key=lambda r: abs(r.get("score") or 0.0), reverse=True)

    return {
        "kind": "junctions",
        "shape": list(shape),
        "num_junctions": n_junc,
        "num_tracks": n_tracks,
        "junctions_returned": min(len(rows), max_junctions),
        "junctions": rows[:max_junctions],
    }


def _summarize_gene_expression_data(
    ged: Any,
    *,
    alt_ged: Any = None,
    max_genes: int = 100,
) -> Dict[str, Any]:
    """Summarize AlphaGenome v2 ``GeneExpressionData`` (per-gene CPM predictions)."""
    if isinstance(ged, dict):
        return ged
    values = getattr(ged, "values", None)
    gene_rows = _extract_meta_rows(getattr(ged, "gene_metadata", None))
    track_rows = _extract_meta_rows(getattr(ged, "track_metadata", None))
    mat, shape = _to_2d_float_matrix(values)
    alt_mat = None
    if alt_ged is not None:
        alt_mat, _ = _to_2d_float_matrix(getattr(alt_ged, "values", None))

    try:
        import numpy as np  # type: ignore

        is_np = isinstance(mat, np.ndarray)
    except Exception:  # noqa: BLE001
        is_np = False

    n_genes = int(shape[0]) if shape else len(gene_rows)
    n_tracks = int(shape[-1]) if len(shape) >= 2 else len(track_rows)
    genes_out: List[Dict[str, Any]] = []
    for i in range(n_genes):
        gmeta = gene_rows[i] if i < len(gene_rows) else {}
        ref_cpm = float(mat[i].mean()) if (is_np and mat.size and i < mat.shape[0]) else 0.0
        entry: Dict[str, Any] = {
            "gene_id": str(gmeta.get("gene_id") or gmeta.get("Gene ID") or f"gene_{i}"),
            "gene_name": str(gmeta.get("gene_name") or gmeta.get("name") or gmeta.get("gene_id") or f"gene_{i}"),
            "strand": str(gmeta.get("strand") or "."),
            "cpm": round(ref_cpm, 5),
        }
        if alt_mat is not None and is_np and getattr(alt_mat, "size", 0) and i < alt_mat.shape[0]:
            alt_cpm = float(alt_mat[i].mean())
            lfc = math.log2((alt_cpm + 1e-3) / (ref_cpm + 1e-3))
            entry["ref_cpm"] = round(ref_cpm, 5)
            entry["alt_cpm"] = round(alt_cpm, 5)
            entry["delta_cpm"] = round(alt_cpm - ref_cpm, 5)
            entry["log2fc"] = round(lfc, 5)
        genes_out.append(entry)

    if alt_ged is not None:
        genes_out.sort(key=lambda r: abs(r.get("log2fc") or 0.0), reverse=True)
    else:
        genes_out.sort(key=lambda r: r.get("cpm") or 0.0, reverse=True)

    return {
        "kind": "gene_expression",
        "shape": list(shape),
        "num_genes": n_genes,
        "num_tracks": n_tracks,
        "tracks": [{k: str(v) for k, v in r.items() if v is not None} for r in track_rows[:16]],
        "genes_returned": min(len(genes_out), max_genes),
        "genes": genes_out[:max_genes],
    }


def _summarize_contact_maps(
    track: Any,
    *,
    alt_track: Any = None,
    max_tracks: int = 6,
    matrix_bins: int = 48,
    interval_meta: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Summarize 3D ``CONTACT_MAPS`` ``TrackData`` preserving genuine 2D (L, L) matrices."""
    if isinstance(track, dict):
        return track
    arr, shape = _to_float_ndarray(getattr(track, "values", None))
    alt_arr = None
    if alt_track is not None:
        alt_arr, _ = _to_float_ndarray(getattr(alt_track, "values", None))
    meta_rows = _extract_meta_rows(getattr(track, "metadata", None))
    resolution = getattr(track, "resolution", None)

    n_tracks = int(shape[-1]) if len(shape) >= 3 else (1 if len(shape) == 2 else 0)
    limit = min(n_tracks, max_tracks)
    tracks_out: List[Dict[str, Any]] = []

    try:
        import numpy as np  # type: ignore

        is_np = isinstance(arr, np.ndarray)
    except Exception:  # noqa: BLE001
        is_np = False

    for idx in range(limit):
        if is_np and arr.ndim == 3:
            sub = arr[:, :, idx]
            alt_sub = alt_arr[:, :, idx] if (alt_arr is not None and isinstance(alt_arr, np.ndarray) and alt_arr.ndim == 3 and idx < alt_arr.shape[-1]) else None
        elif is_np and arr.ndim == 2:
            sub = arr
            alt_sub = alt_arr if (alt_arr is not None and isinstance(alt_arr, np.ndarray) and alt_arr.ndim == 2) else None
        else:
            continue

        mat_ds = _downsample_2d(sub, size=matrix_bins)
        info: Dict[str, Any] = {
            "track_index": idx,
            "min": round(float(sub.min()) if sub.size else 0.0, 5),
            "max": round(float(sub.max()) if sub.size else 0.0, 5),
            "mean": round(float(sub.mean()) if sub.size else 0.0, 5),
            "matrix_bins": len(mat_ds),
            "matrix": mat_ds,
        }
        if alt_sub is not None and alt_sub.shape == sub.shape:
            diff_sub = alt_sub - sub
            info["alt_matrix"] = _downsample_2d(alt_sub, size=matrix_bins)
            info["diff_matrix"] = _downsample_2d(diff_sub, size=matrix_bins)
            info["max_abs_diff"] = round(float(abs(diff_sub).max()) if diff_sub.size else 0.0, 5)
            info["mean_abs_diff"] = round(float(abs(diff_sub).mean()) if diff_sub.size else 0.0, 5)
        if idx < len(meta_rows):
            _copy_meta_fields(meta_rows[idx], info)
        tracks_out.append(info)

    iv = getattr(track, "interval", None)
    iv_dict = interval_meta or (
        {"chromosome": iv.chromosome, "start": int(iv.start), "end": int(iv.end), "strand": str(getattr(iv, "strand", "."))}
        if iv is not None and hasattr(iv, "chromosome") else None
    )
    return {
        "kind": "contact_maps",
        "shape": list(shape),
        "num_positions": int(shape[0]) if shape else 0,
        "num_tracks": n_tracks,
        "resolution": int(resolution) if resolution is not None else None,
        "interval": iv_dict,
        "tracks_returned": len(tracks_out),
        "tracks": tracks_out,
    }


def _summarize_track_data(
    track: Any,
    max_tracks: int = 24,
    profile_bins: int = 256,
    *,
    alt_track: Any = None,
    interval_meta: Optional[Dict[str, Any]] = None,
    variant_pos: Optional[int] = None,
    zoom_bp: int = 4096,
) -> Dict[str, Any]:
    """Convert an AlphaGenome TrackData-like object into a rich coordinate-aware JSON summary."""
    # Dispatch specialized AlphaGenome containers cleanly
    if hasattr(track, "junctions") and not isinstance(track, dict):
        return _summarize_junction_data(track, alt_jdata=alt_track)
    if hasattr(track, "gene_metadata") and not isinstance(track, dict):
        return _summarize_gene_expression_data(track, alt_ged=alt_track)

    values = getattr(track, "values", None)
    if values is None and isinstance(track, dict):
        return track

    raw_arr, raw_shape = _to_float_ndarray(values)
    if len(raw_shape) == 3 and raw_shape[0] == raw_shape[1]:
        return _summarize_contact_maps(
            track, alt_track=alt_track, interval_meta=interval_meta
        )

    mat, shape = _to_2d_float_matrix(values)
    resolution = getattr(track, "resolution", None)
    res_bp = int(resolution) if resolution is not None else 1
    meta_rows = _extract_meta_rows(getattr(track, "metadata", None))

    iv = getattr(track, "interval", None)
    iv_dict = interval_meta
    if iv is not None and hasattr(iv, "chromosome"):
        iv_dict = {
            "chromosome": str(iv.chromosome),
            "start": int(iv.start),
            "end": int(iv.end),
            "strand": str(getattr(iv, "strand", ".") or "."),
        }

    alt_mat = None
    if alt_track is not None:
        alt_mat, _ = _to_2d_float_matrix(getattr(alt_track, "values", None))

    n_positions = int(shape[0]) if shape else 0
    n_tracks = int(shape[-1]) if len(shape) >= 2 else (1 if shape else 0)
    track_summaries: List[Dict[str, Any]] = []

    try:
        import numpy as np  # type: ignore

        is_np = isinstance(mat, np.ndarray)
    except Exception:  # noqa: BLE001
        is_np = False

    # Compute optional zoomed slice indices centered on variant_pos
    zoom_slice: Optional[Tuple[int, int, int, int]] = None
    if variant_pos is not None and iv_dict and n_positions > 0 and zoom_bp > 0:
        iv_start = int(iv_dict["start"])
        iv_end = int(iv_dict["end"])
        iv_width = max(1, iv_end - iv_start)
        half = min(zoom_bp // 2, iv_width // 2)
        z_start_bp = max(iv_start, int(variant_pos) - half)
        z_end_bp = min(iv_end, int(variant_pos) + half)
        if z_end_bp > z_start_bp:
            i0 = max(0, min(n_positions - 1, int((z_start_bp - iv_start) * n_positions / iv_width)))
            i1 = max(i0 + 1, min(n_positions, int((z_end_bp - iv_start) * n_positions / iv_width)))
            zoom_slice = (i0, i1, z_start_bp, z_end_bp)

    limit = min(n_tracks, max_tracks)
    for idx in range(limit):
        if is_np and mat.size > 0:
            col = mat[:, idx]
            mn = float(col.min())
            mx = float(col.max())
            mean = float(col.mean())
            peak_idx = int(col.argmax())
            binned = _downsample_1d(col, profile_bins)
        elif isinstance(mat, list) and mat:
            col_list = [row[idx] for row in mat if idx < len(row)]
            mn = min(col_list) if col_list else 0.0
            mx = max(col_list) if col_list else 0.0
            mean = (sum(col_list) / len(col_list)) if col_list else 0.0
            peak_idx = col_list.index(mx) if col_list else 0
            binned = _downsample_1d(col_list, profile_bins)
        else:
            mn = mx = mean = 0.0
            peak_idx = 0
            binned = []

        info: Dict[str, Any] = {
            "track_index": idx,
            "min": round(mn, 6),
            "max": round(mx, 6),
            "mean": round(mean, 6),
            "peak_position_index": peak_idx,
            "binned_profile": binned,
        }
        if iv_dict and n_positions > 0:
            iv_start = int(iv_dict["start"])
            iv_width = max(1, int(iv_dict["end"]) - iv_start)
            info["peak_genomic_position"] = int(iv_start + (peak_idx + 0.5) * iv_width / n_positions)

        if alt_mat is not None and is_np and isinstance(alt_mat, type(mat)) and alt_mat.shape == mat.shape and alt_mat.size > 0:
            alt_col = alt_mat[:, idx]
            diff_col = alt_col - col
            info["alt_min"] = round(float(alt_col.min()), 6)
            info["alt_max"] = round(float(alt_col.max()), 6)
            info["alt_mean"] = round(float(alt_col.mean()), 6)
            info["max_abs_diff"] = round(float(abs(diff_col).max()), 6)
            info["signed_mean_diff"] = round(float(diff_col.mean()), 6)
            info["alt_binned_profile"] = _downsample_1d(alt_col, profile_bins)
            info["diff_binned_profile"] = _downsample_1d(diff_col, profile_bins)
            if zoom_slice is not None:
                i0, i1, _zs, _ze = zoom_slice
                info["zoom_ref_profile"] = _downsample_1d(col[i0:i1], min(160, i1 - i0))
                info["zoom_alt_profile"] = _downsample_1d(alt_col[i0:i1], min(160, i1 - i0))
                info["zoom_diff_profile"] = _downsample_1d(diff_col[i0:i1], min(160, i1 - i0))
        elif zoom_slice is not None and is_np and mat.size > 0:
            i0, i1, _zs, _ze = zoom_slice
            info["zoom_ref_profile"] = _downsample_1d(col[i0:i1], min(160, i1 - i0))

        if idx < len(meta_rows):
            _copy_meta_fields(meta_rows[idx], info)
        track_summaries.append(info)

    out: Dict[str, Any] = {
        "kind": "tracks",
        "shape": list(shape),
        "num_positions": n_positions,
        "num_tracks": n_tracks,
        "resolution": res_bp if resolution is not None else None,
        "profile_bins": len(track_summaries[0]["binned_profile"]) if track_summaries else 0,
        "tracks_returned": len(track_summaries),
        "tracks": track_summaries,
    }
    if iv_dict:
        out["interval"] = iv_dict
        if out["profile_bins"]:
            out["bin_size_bp"] = round((int(iv_dict["end"]) - int(iv_dict["start"])) / out["profile_bins"], 2)
    if zoom_slice is not None and iv_dict:
        out["zoom_interval"] = {
            "chromosome": iv_dict["chromosome"],
            "start": zoom_slice[2],
            "end": zoom_slice[3],
        }
    return out


def _apply_output_filters(output_obj: Any, *, strand: str = "all", observed_only: bool = False) -> Any:
    """Apply AlphaGenome's native ``filter_to_observed`` and ``filter_to_strand`` helpers when supported."""
    obj = output_obj
    if observed_only and hasattr(obj, "filter_to_observed"):
        try:
            obj = obj.filter_to_observed()
        except Exception as exc:  # noqa: BLE001
            logger.debug("filter_to_observed skipped: %s", exc)
    if strand in ("+", "-", ".") and hasattr(obj, "filter_to_strand"):
        try:
            obj = obj.filter_to_strand(strand)
        except Exception as exc:  # noqa: BLE001
            logger.debug("filter_to_strand(%s) skipped: %s", strand, exc)
    return obj


def _summarize_prediction_output(
    output_obj: Any,
    requested_outputs: Sequence[str],
    *,
    alt_output_obj: Any = None,
    interval_meta: Optional[Dict[str, Any]] = None,
    variant_pos: Optional[int] = None,
    zoom_bp: int = 4096,
    variant_obj: Any = None,
) -> Dict[str, Any]:
    """Summarize all requested modalities on an AlphaGenome ``Output`` (optionally paired with alt)."""
    tracks_by_modality: Dict[str, Any] = {}
    for out_name in requested_outputs:
        attr = out_name.lower()
        track = getattr(output_obj, attr, None)
        if track is None and isinstance(output_obj, dict):
            track = output_obj.get(attr) or output_obj.get(out_name)
        if track is None:
            continue
        alt_track = None
        if alt_output_obj is not None:
            alt_track = getattr(alt_output_obj, attr, None)
            if alt_track is None and isinstance(alt_output_obj, dict):
                alt_track = alt_output_obj.get(attr) or alt_output_obj.get(out_name)
            # Align indels cleanly when supported by TrackData.align_alternate()
            if alt_track is not None and variant_obj is not None and hasattr(alt_track, "align_alternate"):
                try:
                    alt_track = alt_track.align_alternate(variant_obj)
                except Exception:  # noqa: BLE001
                    pass
        tracks_by_modality[out_name] = _summarize_track_data(
            track,
            alt_track=alt_track,
            interval_meta=interval_meta,
            variant_pos=variant_pos,
            zoom_bp=zoom_bp,
        )
    return tracks_by_modality


def _summarize_variant_deltas(ref_obj: Any, alt_obj: Any, requested_outputs: Sequence[str]) -> Dict[str, Any]:
    """Compute per-modality reference vs alternate effect metrics for variant mode."""
    deltas: Dict[str, Any] = {}
    for out_name in requested_outputs:
        attr = out_name.lower()
        ref_t = getattr(ref_obj, attr, None)
        alt_t = getattr(alt_obj, attr, None)
        if ref_t is None or alt_t is None:
            continue
        ref_mat, shape = _to_2d_float_matrix(getattr(ref_t, "values", None))
        alt_mat, _ = _to_2d_float_matrix(getattr(alt_t, "values", None))
        try:
            import numpy as np  # type: ignore

            if isinstance(ref_mat, np.ndarray) and isinstance(alt_mat, np.ndarray) and ref_mat.shape == alt_mat.shape and ref_mat.size > 0:
                diff = alt_mat - ref_mat
                deltas[out_name] = {
                    "shape": list(shape),
                    "mean_abs_diff": round(float(np.abs(diff).mean()), 6),
                    "max_abs_diff": round(float(np.abs(diff).max()), 6),
                    "signed_mean_diff": round(float(diff.mean()), 6),
                    "l2_norm": round(float(np.linalg.norm(diff)), 6),
                }
                continue
        except Exception:  # noqa: BLE001
            pass
        if isinstance(ref_mat, list) and isinstance(alt_mat, list) and ref_mat and len(ref_mat) == len(alt_mat):
            flat_diff = [
                alt_mat[r][c] - ref_mat[r][c]
                for r in range(len(ref_mat))
                for c in range(min(len(ref_mat[r]), len(alt_mat[r])))
            ]
            if flat_diff:
                abs_d = [abs(x) for x in flat_diff]
                deltas[out_name] = {
                    "shape": list(shape),
                    "mean_abs_diff": round(sum(abs_d) / len(abs_d), 6),
                    "max_abs_diff": round(max(abs_d), 6),
                    "signed_mean_diff": round(sum(flat_diff) / len(flat_diff), 6),
                }
    return deltas


def _resolve_variant_scorers(
    variant_scorers_mod: Any,
    org_enum: Any,
    requested_scorers: Any = None,
    *,
    requested_outputs: Optional[Sequence[str]] = None,
) -> List[Any]:
    """Build list of AlphaGenome variant scorer objects from user keys or recommended defaults."""
    rec_map = getattr(variant_scorers_mod, "RECOMMENDED_VARIANT_SCORERS", {}) or {}
    if requested_scorers in (None, "", "recommended", "all"):
        if requested_outputs:
            # Prefer scorers matching requested modalities when available, else full recommended set
            matched = [rec_map[k] for k in requested_outputs if k in rec_map]
            if matched:
                return matched
        if hasattr(variant_scorers_mod, "get_recommended_scorers"):
            try:
                return list(variant_scorers_mod.get_recommended_scorers(org_enum))
            except Exception:  # noqa: BLE001
                pass
        return list(rec_map.values())

    if isinstance(requested_scorers, str):
        keys = [k.strip().upper().replace("-", "_") for k in re.split(r"[,;\s]+", requested_scorers) if k.strip()]
    elif isinstance(requested_scorers, (list, tuple, set)):
        keys = [str(k).strip().upper().replace("-", "_") for k in requested_scorers if str(k).strip()]
    else:
        keys = []

    if "RECOMMENDED" in keys or "ALL" in keys:
        if hasattr(variant_scorers_mod, "get_recommended_scorers"):
            return list(variant_scorers_mod.get_recommended_scorers(org_enum))
        return list(rec_map.values())

    selected = []
    unknown = []
    for k in keys:
        if k in rec_map:
            selected.append(rec_map[k])
        else:
            unknown.append(k)
    if unknown and not selected:
        raise ValueError(
            f"Unknown variant scorer(s): {', '.join(unknown)}. Available: {', '.join(sorted(rec_map.keys()))}."
        )
    return selected or list(rec_map.values())


def _with_derived_scorers(variant_scorers: Any, derived_outputs: Sequence[str]) -> Any:
    """Add scorers for derived outputs (Polyadenylation) to an explicit scorer list.

    A blank / "recommended" / "all" value already resolves to scorers that match the requested
    outputs, so only an explicit list needs the derived scorer appended.
    """
    if not derived_outputs or variant_scorers in (None, "", "recommended", "all"):
        return variant_scorers
    if isinstance(variant_scorers, str):
        keys = [k.strip().upper().replace("-", "_") for k in re.split(r"[,;\s]+", variant_scorers) if k.strip()]
    elif isinstance(variant_scorers, (list, tuple, set)):
        keys = [str(k).strip().upper().replace("-", "_") for k in variant_scorers if str(k).strip()]
    else:
        return variant_scorers
    if any(k in ("RECOMMENDED", "ALL") for k in keys):
        return variant_scorers
    for out in derived_outputs:
        if out not in keys:
            keys.append(out)
    return keys


def _tidy_anndata_scores(
    scores_obj: Any,
    variant_scorers_mod: Any,
    *,
    max_rows: int = 500,
) -> Dict[str, Any]:
    """Flatten AlphaGenome AnnData variant/interval score outputs via ``tidy_scores()``."""
    df = None
    if variant_scorers_mod is not None and hasattr(variant_scorers_mod, "tidy_scores"):
        try:
            df = variant_scorers_mod.tidy_scores(scores_obj, match_gene_strand=True)
        except Exception as exc:  # noqa: BLE001
            logger.debug("tidy_scores fallback: %s", exc)
            try:
                df = variant_scorers_mod.tidy_scores(scores_obj)
            except Exception:  # noqa: BLE001
                df = None

    rows: List[Dict[str, Any]] = []
    if df is not None and hasattr(df, "to_dict"):
        try:
            for rec in df.to_dict(orient="records"):
                clean: Dict[str, Any] = {}
                for k, v in rec.items():
                    if v is None:
                        continue
                    if isinstance(v, float):
                        if math.isnan(v) or math.isinf(v):
                            continue
                        clean[str(k)] = round(v, 6)
                    elif isinstance(v, (int, bool)):
                        clean[str(k)] = v
                    else:
                        s = str(v).strip()
                        if s and s.lower() != "nan":
                            clean[str(k)] = s
                if clean:
                    rows.append(clean)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Could not convert tidy_scores DataFrame: %s", exc)

    def _sort_key(r: Dict[str, Any]) -> Tuple[float, float]:
        q = abs(_safe_float(r.get("quantile_score")) or 0.0)
        raw = abs(_safe_float(r.get("raw_score")) or 0.0)
        return (q, raw)

    rows.sort(key=_sort_key, reverse=True)

    # Per-modality top summary
    by_modality: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        mod = str(r.get("output_type") or r.get("variant_scorer") or "OTHER")
        q = _safe_float(r.get("quantile_score"))
        raw = _safe_float(r.get("raw_score")) or 0.0
        cur = by_modality.get(mod)
        if cur is None:
            by_modality[mod] = {
                "count": 1,
                "top_quantile": q,
                "top_raw": raw,
                "top_track": r.get("track_name") or r.get("biosample_name") or "",
                "top_gene": r.get("gene_name") or "",
            }
        else:
            cur["count"] += 1

    return {
        "total_scores": len(rows),
        "scores_returned": min(len(rows), max_rows),
        "by_modality": by_modality,
        "rows": rows[:max_rows],
    }


def _summarize_ism_output(
    ism_scores: Any,
    ism_interval_meta: Dict[str, Any],
    ism_mod: Any,
    *,
    scorer_name: str,
) -> Dict[str, Any]:
    """Extract 4xL ISM contribution matrix + top single-nucleotide substitutions."""
    # Each element in ism_scores is a list[AnnData] (one per scorer) for one mutated variant
    variants: List[Any] = []
    scalar_scores: List[float] = []
    top_mutations: List[Dict[str, Any]] = []

    for per_var in (ism_scores or []):
        if not per_var:
            continue
        adata = per_var[0] if isinstance(per_var, (list, tuple)) else per_var
        uns = getattr(adata, "uns", None) or {}
        var = uns.get("variant")
        x = getattr(adata, "X", None)
        score_val = 0.0
        try:
            import numpy as np  # type: ignore

            arr = np.asarray(x, dtype=float)
            if arr.size:
                score_val = float(np.nanmean(arr))
        except Exception:  # noqa: BLE001
            score_val = 0.0
        if var is not None:
            variants.append(var)
            scalar_scores.append(score_val)
            top_mutations.append({
                "chromosome": str(getattr(var, "chromosome", ism_interval_meta["chromosome"])),
                "position": int(getattr(var, "position", 0)),
                "reference_bases": str(getattr(var, "reference_bases", "")),
                "alternate_bases": str(getattr(var, "alternate_bases", "")),
                "score": round(score_val, 6),
            })

    matrix_rows: List[List[float]] = []
    position_importance: List[float] = []
    ref_bases: List[str] = []
    start = int(ism_interval_meta["start"])
    end = int(ism_interval_meta["end"])
    width = max(0, end - start)

    # Build ref sequence from mutations if available
    ref_by_pos: Dict[int, str] = {}
    score_by_pos_base: Dict[Tuple[int, str], float] = {}
    for m in top_mutations:
        p = m["position"]
        if m["reference_bases"]:
            ref_by_pos[p] = m["reference_bases"][0]
        if m["alternate_bases"]:
            score_by_pos_base[(p, m["alternate_bases"][0])] = m["score"]

    # Prefer official ism.ism_matrix when available
    used_sdk_matrix = False
    if ism_mod is not None and hasattr(ism_mod, "ism_matrix") and variants:
        try:
            mat = ism_mod.ism_matrix(
                scalar_scores,
                variants,
                multiply_by_sequence=False,
                require_fully_filled=False,
            )
            matrix_rows = [[round(float(v), 5) for v in row] for row in mat.tolist()]
            used_sdk_matrix = True
        except Exception:  # noqa: BLE001
            used_sdk_matrix = False

    if not used_sdk_matrix and width > 0:
        for offset in range(width):
            gpos = start + offset + 1  # 1-based variant position
            row = [round(score_by_pos_base.get((gpos, b), 0.0), 5) for b in "ACGT"]
            matrix_rows.append(row)

    for offset in range(len(matrix_rows)):
        gpos = start + offset + 1
        ref_bases.append(ref_by_pos.get(gpos, "N"))
        position_importance.append(round(sum(abs(v) for v in matrix_rows[offset]), 5))

    top_mutations.sort(key=lambda m: abs(m["score"]), reverse=True)
    return {
        "kind": "ism",
        "scorer": scorer_name,
        "ism_interval": ism_interval_meta,
        "vocabulary": ["A", "C", "G", "T"],
        "reference_sequence": "".join(ref_bases),
        "matrix": matrix_rows,
        "position_importance": position_importance,
        "num_variants_scored": len(top_mutations),
        "top_mutations": top_mutations[:60],
    }


def _summarize_gradients_output(grad_out: Any, *, profile_bins: int = 256) -> Dict[str, Any]:
    """Summarize AlphaGenome v2 ``InputGradientsOutput`` for enhancer-to-gene attribution."""
    grads = getattr(grad_out, "gradients", None)
    iv = getattr(grad_out, "interval", None)
    target_gene = getattr(grad_out, "target_gene", None)
    scalar_score = _safe_float(getattr(grad_out, "scalar_score", None))
    output_type = getattr(grad_out, "output_type", None)

    iv_dict = (
        {"chromosome": str(iv.chromosome), "start": int(iv.start), "end": int(iv.end), "strand": str(getattr(iv, "strand", "."))}
        if iv is not None and hasattr(iv, "chromosome") else None
    )
    arr, shape = _to_float_ndarray(grads)
    saliency_1d: List[float] = []
    top_peaks: List[Dict[str, Any]] = []

    try:
        import numpy as np  # type: ignore

        if isinstance(arr, np.ndarray) and arr.size > 0:
            # Collapse base/channel axis via L2 / sum(|grad|) to 1D genomic saliency
            sal = np.abs(arr).sum(axis=-1) if arr.ndim >= 2 else np.abs(arr)
            saliency_1d = _downsample_1d(sal, profile_bins)
            if iv_dict and saliency_1d:
                iv_start = iv_dict["start"]
                iv_width = max(1, iv_dict["end"] - iv_start)
                tss = (iv_start + iv_dict["end"]) // 2
                n_bins = len(saliency_1d)
                ranked = sorted(enumerate(saliency_1d), key=lambda x: x[1], reverse=True)[:15]
                for b_idx, val in ranked:
                    pos = int(iv_start + (b_idx + 0.5) * iv_width / n_bins)
                    top_peaks.append({
                        "bin_index": b_idx,
                        "position": pos,
                        "distance_to_tss_bp": pos - tss,
                        "saliency": round(float(val), 6),
                    })
    except Exception:  # noqa: BLE001
        pass

    gene_info: Dict[str, Any] = {}
    if isinstance(target_gene, dict):
        gene_info = {str(k): str(v) for k, v in target_gene.items() if v is not None}
    elif target_gene is not None:
        for attr in ("gene_id", "gene_name", "name", "chromosome", "start", "end", "strand"):
            val = getattr(target_gene, attr, None)
            if val is not None:
                gene_info[attr] = str(val)
        if not gene_info:
            gene_info["label"] = str(target_gene)

    return {
        "kind": "gradients",
        "output_type": getattr(output_type, "name", str(output_type or "")),
        "scalar_score": round(scalar_score, 6) if scalar_score is not None else None,
        "target_gene": gene_info,
        "interval": iv_dict,
        "shape": list(shape),
        "profile_bins": len(saliency_1d),
        "binned_saliency": saliency_1d,
        "top_enhancer_peaks": top_peaks,
    }


def _build_interval_coords(
    chromosome: str,
    interval_start: Any,
    interval_end: Any,
    sequence_length: Any,
    *,
    center_pos: Optional[int] = None,
    interval_str: str = "",
    strand: str = ".",
) -> Tuple[str, int, int, str]:
    parsed_strand = strand if strand in ("+", "-", ".") else "."
    if (interval_str or "").strip():
        parsed = parse_interval_string(interval_str)
        chromosome = parsed["chromosome"]
        interval_start = parsed["start"]
        interval_end = parsed["end"]
        if parsed.get("strand") in ("+", "-", "."):
            parsed_strand = parsed["strand"]

    chrom = (chromosome or "").strip()
    if not chrom:
        raise ValueError("chromosome (e.g. 'chr22') or interval_str (e.g. 'chr22:35677410-36725986') is required.")
    target_len = select_sequence_length(1, sequence_length or 16384)
    start_val = int(str(interval_start).replace(",", "").strip()) if interval_start not in (None, "") else None
    end_val = int(str(interval_end).replace(",", "").strip()) if interval_end not in (None, "") else None
    if start_val is None and end_val is None:
        if center_pos is None:
            raise ValueError("Provide interval_str / interval_start-interval_end (or a variant in variant mode).")
        start_val = max(0, int(center_pos) - (target_len // 2))
        end_val = start_val + target_len
    elif start_val is not None and end_val is None:
        end_val = start_val + target_len
    elif start_val is None and end_val is not None:
        start_val = max(0, end_val - target_len)
    if start_val < 0 or end_val <= start_val:
        raise ValueError("Invalid genomic interval: interval_end must be greater than interval_start >= 0.")
    width = end_val - start_val
    if width not in VALID_SEQUENCE_LENGTHS:
        chosen = select_sequence_length(width, sequence_length)
        mid = (start_val + end_val) // 2
        start_val = max(0, mid - (chosen // 2))
        end_val = start_val + chosen
    return chrom, int(start_val), int(end_val), parsed_strand


def _build_ism_subinterval(
    interval_meta: Dict[str, Any],
    *,
    ism_interval_str: str = "",
    ism_width: Any = 32,
    center_pos: Optional[int] = None,
    max_width: int = 256,
) -> Dict[str, Any]:
    if (ism_interval_str or "").strip():
        parsed = parse_interval_string(ism_interval_str)
        width = parsed["end"] - parsed["start"]
        if width > max_width:
            mid = (parsed["start"] + parsed["end"]) // 2
            parsed["start"] = max(0, mid - max_width // 2)
            parsed["end"] = parsed["start"] + max_width
        return parsed
    try:
        w = int(str(ism_width or 32).strip())
    except (TypeError, ValueError):
        w = 32
    w = max(4, min(max_width, w))
    mid = int(center_pos) if center_pos is not None else (int(interval_meta["start"]) + int(interval_meta["end"])) // 2
    s = max(int(interval_meta["start"]), mid - w // 2)
    e = min(int(interval_meta["end"]), s + w)
    return {"chromosome": interval_meta["chromosome"], "start": s, "end": e, "strand": interval_meta.get("strand", ".")}


def _to_bool(val: Any, default: bool = False) -> bool:
    if val is None or val == "":
        return default
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in ("1", "true", "yes", "on")


def call_alphagenome_api(
    *,
    prediction_mode: str = "sequence",
    api_version: str = "auto",
    model_version: str = "",
    sequence: str = "",
    alt_sequence: str = "",
    organism: str = "HOMO_SAPIENS",
    sequence_length: Any = 16384,
    requested_outputs: Any = None,
    ontology_terms: Any = None,
    condition: str = "",
    strand: str = "all",
    observed_only: Any = False,
    interval_str: str = "",
    variant_str: str = "",
    chromosome: str = "",
    interval_start: Any = None,
    interval_end: Any = None,
    variant_position: Any = None,
    reference_bases: str = "",
    alternate_bases: str = "",
    run_variant_scorers: Any = True,
    variant_scorers: Any = None,
    run_interval_scorers: Any = False,
    ism_interval: str = "",
    ism_width: Any = 32,
    ism_scorer: str = "DNASE",
    gene_id: str = "",
    gradient_output: str = "RNA_SEQ",
    zoom_bp: Any = 4096,
    endpoint_url: Optional[str] = None,
    api_key: Optional[str] = None,
) -> Dict[str, Any]:
    """Run AlphaGenome via Google DeepMind hosted API (v1/v2) or self-hosted container."""
    mode = str(prediction_mode or "sequence").strip().lower()
    if mode not in SUPPORTED_MODES:
        raise ValueError(f"Unsupported prediction_mode '{prediction_mode}'. Must be one of: {', '.join(SUPPORTED_MODES)}.")

    org = normalize_organism(organism)
    strand_filter = normalize_strand(strand)
    obs_only = _to_bool(observed_only, default=False)
    cond_str = str(condition or "").strip()
    ontologies = normalize_ontology_terms(ontology_terms)
    # In v2, condition can be supplied either via `condition` or first ontology term
    raw_outputs = normalize_requested_outputs(requested_outputs, api_version="auto")
    resolved_api_ver = normalize_api_version(
        api_version,
        mode=mode,
        outputs=raw_outputs,
        condition=cond_str,
        observed_only=obs_only,
    )
    outputs = normalize_requested_outputs(requested_outputs, api_version=resolved_api_ver)
    # Derived outputs (Polyadenylation) are scored from the RNA-seq track, so the model is asked
    # for the predicted tracks only; the derived output stays in ``outputs`` to pick its scorer.
    derived_outputs = [o for o in outputs if o in DERIVED_OUTPUT_TYPES]
    track_outputs = [o for o in outputs if o not in DERIVED_OUTPUT_TYPES]
    if derived_outputs and "RNA_SEQ" not in track_outputs:
        track_outputs.append("RNA_SEQ")
    track_outputs = track_outputs or ["RNA_SEQ", "DNASE"]
    alt_sequence_clean = clean_dna_sequence(alt_sequence) if mode == "sequence" else ""
    try:
        zoom_window_bp = max(256, min(1048576, int(str(zoom_bp or 4096).strip())))
    except (TypeError, ValueError):
        zoom_window_bp = 4096

    target_url = (endpoint_url or resolve_alphagenome_url()).strip()

    # Validate mode-specific inputs upfront
    padded_seq = ""
    raw_seq_len = 0
    effective_len = select_sequence_length(1, sequence_length or 16384)
    interval_meta: Optional[Dict[str, Any]] = None
    variants_meta: List[Dict[str, Any]] = []
    ism_meta: Optional[Dict[str, Any]] = None
    clean_gene_id = str(gene_id or "").strip()

    padded_alt_seq = ""
    alt_seq_len = 0
    if mode == "sequence":
        if alt_sequence_clean:
            padded_seq, padded_alt_seq, raw_seq_len, alt_seq_len, effective_len = pad_dna_sequence_pair(
                sequence, alt_sequence_clean, sequence_length
            )
        else:
            padded_seq, raw_seq_len, effective_len = pad_dna_sequence(sequence, sequence_length)
        if (interval_str or "").strip():
            interval_meta = parse_interval_string(interval_str)
    elif mode == "interval":
        chrom, start_i, end_i, iv_strand = _build_interval_coords(
            chromosome, interval_start, interval_end, sequence_length,
            interval_str=interval_str, strand=strand_filter,
        )
        effective_len = end_i - start_i
        interval_meta = {"chromosome": chrom, "start": start_i, "end": end_i, "strand": iv_strand}
    elif mode in ("variant", "score_variant"):
        variants_meta = parse_variants_input(
            variant_str=variant_str,
            chromosome=chromosome,
            variant_position=variant_position,
            reference_bases=reference_bases,
            alternate_bases=alternate_bases,
        )
        if not variants_meta:
            raise ValueError(
                "A genetic variant is required (e.g. variant_str='chr22:36201698:A>C' or chromosome + variant_position + reference_bases + alternate_bases)."
            )
        first_v = variants_meta[0]
        chrom, start_i, end_i, iv_strand = _build_interval_coords(
            chromosome or first_v["chromosome"],
            interval_start,
            interval_end,
            sequence_length,
            center_pos=first_v["position"],
            interval_str=interval_str,
            strand=strand_filter,
        )
        effective_len = end_i - start_i
        interval_meta = {"chromosome": chrom, "start": start_i, "end": end_i, "strand": iv_strand}
    elif mode == "ism":
        variants_meta = parse_variants_input(
            variant_str=variant_str,
            chromosome=chromosome,
            variant_position=variant_position,
            reference_bases=reference_bases,
            alternate_bases=alternate_bases,
        )
        center_pos = variants_meta[0]["position"] if variants_meta else None
        ref_chrom = chromosome or (variants_meta[0]["chromosome"] if variants_meta else "")
        if not ref_chrom and (ism_interval or "").strip():
            parsed_ism = parse_interval_string(ism_interval)
            ref_chrom = parsed_ism["chromosome"]
            center_pos = (parsed_ism["start"] + parsed_ism["end"]) // 2
        chrom, start_i, end_i, iv_strand = _build_interval_coords(
            ref_chrom, interval_start, interval_end, sequence_length,
            center_pos=center_pos, interval_str=interval_str, strand=strand_filter,
        )
        effective_len = end_i - start_i
        interval_meta = {"chromosome": chrom, "start": start_i, "end": end_i, "strand": iv_strand}
        ism_meta = _build_ism_subinterval(
            interval_meta, ism_interval_str=ism_interval, ism_width=ism_width, center_pos=center_pos
        )
    elif mode == "gradients":
        if not clean_gene_id:
            raise ValueError("gene_id (Ensembl gene ID, e.g. 'ENSG00000188157') is required for gradients mode.")
        if effective_len not in (131072, 1048576):
            effective_len = 1048576 if effective_len >= 524288 else 131072

    # --- Self-hosted Model Library / custom HTTP container ---
    if not is_google_alphagenome_url(target_url):
        if mode in ("score_variant", "ism", "gradients"):
            raise ValueError(
                f"Mode '{mode}' currently runs on the hosted Google DeepMind AlphaGenome API "
                "(gdmscience.googleapis.com). Switch Endpoint back to Default or use sequence/interval/variant mode."
            )
        v2_requested = [o for o in track_outputs if o in V2_ONLY_OUTPUT_TYPES]
        if v2_requested:
            raise ValueError(
                f"AlphaGenome v2 output modality/modalities ({', '.join(v2_requested)}) require the hosted "
                "Google DeepMind AlphaGenome API v2 (gdmscience.googleapis.com); the self-hosted JAX container "
                "supports the 11 v1 modalities only."
            )
        if padded_alt_seq:
            raise ValueError(
                "REF vs ALT custom-sequence comparison currently runs on the hosted Google DeepMind AlphaGenome API "
                "(gdmscience.googleapis.com). Switch Endpoint back to Default, or submit the reference sequence alone."
            )
        payload: Dict[str, Any] = {
            "prediction_mode": mode,
            "organism": org,
            "sequence_length": effective_len,
            "requested_outputs": [o for o in track_outputs if o in V1_OUTPUT_TYPES] or ["RNA_SEQ", "DNASE"],
            "strand": strand_filter,
            "zoom_bp": zoom_window_bp,
        }
        if ontologies:
            payload["ontology_terms"] = ontologies
        if mode == "sequence":
            payload["sequence"] = padded_seq
            payload["input_sequence_length"] = raw_seq_len
        if interval_meta:
            payload.update(
                chromosome=interval_meta["chromosome"],
                interval_start=interval_meta["start"],
                interval_end=interval_meta["end"],
                interval_str=f"{interval_meta['chromosome']}:{interval_meta['start']}-{interval_meta['end']}:{interval_meta.get('strand', '.')}",
            )
        if variants_meta:
            v0 = variants_meta[0]
            payload.update(
                variant_position=v0["position"],
                reference_bases=v0["reference_bases"],
                alternate_bases=v0["alternate_bases"],
                variant_str=v0["label"],
            )
        # Never forward ALPHAGENOME_API_KEY to non-Google endpoints!
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        resp = requests.post(
            target_url,
            headers=headers,
            json=payload,
            timeout=(30, _read_timeout(target_url, 300)),
        )
        if resp.status_code != 200:
            detail = resp.text[:400]
            try:
                err_body = resp.json()
                detail = err_body.get("detail") or err_body.get("message") or detail
            except Exception:  # noqa: BLE001
                pass
            raise RuntimeError(f"Self-hosted AlphaGenome container returned HTTP {resp.status_code}: {detail}")
        body = resp.json()
        if isinstance(body, dict):
            body.setdefault("backend", "self_hosted_container")
            body.setdefault("api_version", "container")
            body.setdefault("links", ALPHAGENOME_LINKS)
        return body

    # --- Hosted Google DeepMind AlphaGenome API (v1 or v2) ---
    resolved_key = (api_key or "").strip() or str(ALPHAGENOME_API_KEY).strip()
    if not resolved_key:
        raise RuntimeError(
            "ALPHAGENOME_API_KEY is not configured. Save your Google DeepMind AlphaGenome API key in "
            "Server Settings -> API Keys (https://deepmind.google.com/science/alphagenome) or deploy "
            "the self-hosted AlphaGenome container from Model Library."
        )

    dna_client, genome = ensure_alphagenome_client(api_version=resolved_api_ver)
    try:
        vs_mod, is_mod, ism_mod = _import_scorers(api_version=resolved_api_ver)
    except Exception:  # noqa: BLE001
        vs_mod = is_mod = ism_mod = None

    parsed = urlparse(target_url)
    host = parsed.hostname or "gdmscience.googleapis.com"
    port = parsed.port or 443
    address = f"dns:///{host}:{port}"

    create_kwargs: Dict[str, Any] = {"api_key": resolved_key, "address": address}
    if model_version and hasattr(dna_client, "ModelVersion"):
        mv_key = str(model_version).strip().upper()
        if hasattr(dna_client.ModelVersion, mv_key):
            create_kwargs["model_version"] = getattr(dna_client.ModelVersion, mv_key)

    client = dna_client.create(**create_kwargs)
    org_enum = getattr(dna_client.Organism, org)
    out_enums = [getattr(dna_client.OutputType, o) for o in track_outputs if hasattr(dna_client.OutputType, o)]

    # Resolve v2 condition vs v1 ontology_terms
    v2_condition: Optional[str] = None
    if resolved_api_ver == "v2":
        v2_condition = cond_str or (ontologies[0] if ontologies else None)

    t0 = time.monotonic()
    result: Dict[str, Any] = {
        "status": "success",
        "model": "alphagenome",
        "backend": "google_deepmind_api",
        "api_version": resolved_api_ver,
        "mode": mode,
        "organism": org,
        "sequence_length": effective_len,
        "strand_filter": strand_filter,
        "observed_only": obs_only,
        "requested_outputs": outputs,
        "ontology_terms": ontologies or [],
        "condition": v2_condition or "",
        "links": ALPHAGENOME_LINKS,
    }

    if mode == "sequence":
        def _predict_custom_sequence(seq_value: str) -> Any:
            if resolved_api_ver == "v2":
                out_obj = client.predict_sequence(
                    sequence=seq_value,
                    organism=org_enum,
                    requested_outputs=out_enums,
                    condition=v2_condition,
                )
            else:
                out_obj = client.predict_sequence(
                    sequence=seq_value,
                    organism=org_enum,
                    requested_outputs=out_enums,
                    ontology_terms=ontologies,
                )
            return _apply_output_filters(out_obj, strand=strand_filter, observed_only=obs_only)

        raw_out = _predict_custom_sequence(padded_seq)
        result["input_sequence_length"] = raw_seq_len
        if interval_meta:
            result["interval"] = interval_meta
        if padded_alt_seq:
            # Paired REF vs ALT custom sequences (SNVs / indels that are not in a reference genome).
            alt_out = _predict_custom_sequence(padded_alt_seq)
            result["alt_sequence_length"] = alt_seq_len
            result["sequence_comparison"] = summarize_sequence_pair_difference(sequence, alt_sequence_clean)
            result["reference_tracks"] = _summarize_prediction_output(
                raw_out, track_outputs, alt_output_obj=alt_out, interval_meta=interval_meta
            )
            result["alternate_tracks"] = _summarize_prediction_output(
                alt_out, track_outputs, interval_meta=interval_meta
            )
            result["variant_effects"] = _summarize_variant_deltas(raw_out, alt_out, track_outputs)
        else:
            result["tracks"] = _summarize_prediction_output(raw_out, track_outputs, interval_meta=interval_meta)

    elif mode == "interval":
        assert interval_meta is not None
        iv = genome.Interval(
            chromosome=interval_meta["chromosome"],
            start=interval_meta["start"],
            end=interval_meta["end"],
            strand=interval_meta.get("strand", "."),
        )
        if resolved_api_ver == "v2":
            raw_out = client.predict_interval(
                interval=iv,
                organism=org_enum,
                requested_outputs=out_enums,
                condition=v2_condition,
            )
        else:
            raw_out = client.predict_interval(
                interval=iv,
                organism=org_enum,
                requested_outputs=out_enums,
                ontology_terms=ontologies,
            )
        raw_out = _apply_output_filters(raw_out, strand=strand_filter, observed_only=obs_only)
        result["interval"] = interval_meta
        result["tracks"] = _summarize_prediction_output(raw_out, track_outputs, interval_meta=interval_meta)

        if _to_bool(run_interval_scorers, default=False) and is_mod is not None and hasattr(client, "score_interval"):
            try:
                rec_iv = list((getattr(is_mod, "RECOMMENDED_INTERVAL_SCORERS", {}) or {}).values())
                if rec_iv:
                    if resolved_api_ver == "v2":
                        iv_scores = client.score_interval(
                            interval=iv, condition=v2_condition, interval_scorers=rec_iv, organism=org_enum
                        )
                    else:
                        iv_scores = client.score_interval(
                            interval=iv, interval_scorers=rec_iv, organism=org_enum
                        )
                    result["interval_scores"] = _tidy_anndata_scores(iv_scores, vs_mod)
            except Exception as exc:  # noqa: BLE001
                logger.warning("AlphaGenome score_interval skipped: %s", exc)
                result["interval_scores_warning"] = str(exc)

    elif mode == "variant":
        assert interval_meta is not None and variants_meta
        v0 = variants_meta[0]
        iv = genome.Interval(
            chromosome=interval_meta["chromosome"],
            start=interval_meta["start"],
            end=interval_meta["end"],
            strand=interval_meta.get("strand", "."),
        )
        var = genome.Variant(
            chromosome=v0["chromosome"],
            position=v0["position"],
            reference_bases=v0["reference_bases"],
            alternate_bases=v0["alternate_bases"],
        )
        if resolved_api_ver == "v2":
            raw_var_out = client.predict_variant(
                interval=iv,
                variant=var,
                organism=org_enum,
                requested_outputs=out_enums,
                condition=v2_condition,
            )
        else:
            raw_var_out = client.predict_variant(
                interval=iv,
                variant=var,
                organism=org_enum,
                requested_outputs=out_enums,
                ontology_terms=ontologies,
            )
        ref_out = _apply_output_filters(raw_var_out.reference, strand=strand_filter, observed_only=obs_only)
        alt_out = _apply_output_filters(raw_var_out.alternate, strand=strand_filter, observed_only=obs_only)

        result["interval"] = interval_meta
        result["variant"] = v0
        result["reference_tracks"] = _summarize_prediction_output(
            ref_out,
            track_outputs,
            alt_output_obj=alt_out,
            interval_meta=interval_meta,
            variant_pos=v0["position"],
            zoom_bp=zoom_window_bp,
            variant_obj=var,
        )
        result["alternate_tracks"] = _summarize_prediction_output(
            alt_out,
            track_outputs,
            interval_meta=interval_meta,
            variant_pos=v0["position"],
            zoom_bp=zoom_window_bp,
        )
        result["variant_effects"] = _summarize_variant_deltas(ref_out, alt_out, track_outputs)

        if _to_bool(run_variant_scorers, default=True) and vs_mod is not None and hasattr(client, "score_variant"):
            try:
                scorers = _resolve_variant_scorers(
                    vs_mod, org_enum, _with_derived_scorers(variant_scorers, derived_outputs), requested_outputs=outputs
                )
                if scorers:
                    if resolved_api_ver == "v2":
                        v_scores = client.score_variant(
                            interval=iv, variant=var, condition=v2_condition, variant_scorers=scorers, organism=org_enum
                        )
                    else:
                        v_scores = client.score_variant(
                            interval=iv, variant=var, variant_scorers=scorers, organism=org_enum
                        )
                    result["variant_scores"] = _tidy_anndata_scores(v_scores, vs_mod)
            except Exception as exc:  # noqa: BLE001
                logger.warning("AlphaGenome score_variant failed: %s", exc)
                result["variant_scores_warning"] = str(exc)

    elif mode == "score_variant":
        assert variants_meta and interval_meta is not None
        if vs_mod is None:
            raise RuntimeError("variant_scorers module is unavailable in the installed alphagenome client.")
        scorers = _resolve_variant_scorers(vs_mod, org_enum, variant_scorers)
        result["variants"] = variants_meta
        result["variant"] = variants_meta[0]
        result["interval"] = interval_meta

        if len(variants_meta) == 1:
            v0 = variants_meta[0]
            iv = genome.Interval(
                chromosome=interval_meta["chromosome"],
                start=interval_meta["start"],
                end=interval_meta["end"],
                strand=interval_meta.get("strand", "."),
            )
            var = genome.Variant(
                chromosome=v0["chromosome"],
                position=v0["position"],
                reference_bases=v0["reference_bases"],
                alternate_bases=v0["alternate_bases"],
            )
            if resolved_api_ver == "v2":
                v_scores = client.score_variant(
                    interval=iv, variant=var, condition=v2_condition, variant_scorers=scorers, organism=org_enum
                )
            else:
                v_scores = client.score_variant(
                    interval=iv, variant=var, variant_scorers=scorers, organism=org_enum
                )
        else:
            iv_list = []
            var_list = []
            for vm in variants_meta:
                c_i, s_i, e_i, st_i = _build_interval_coords(
                    vm["chromosome"], None, None, effective_len, center_pos=vm["position"], strand=strand_filter
                )
                iv_list.append(genome.Interval(chromosome=c_i, start=s_i, end=e_i, strand=st_i))
                var_list.append(genome.Variant(
                    chromosome=vm["chromosome"],
                    position=vm["position"],
                    reference_bases=vm["reference_bases"],
                    alternate_bases=vm["alternate_bases"],
                ))
            if resolved_api_ver == "v2":
                v_scores = client.score_variants(
                    intervals=iv_list, variants=var_list,
                    conditions=[v2_condition] * len(var_list) if v2_condition else None,
                    variant_scorers=scorers, organism=org_enum, progress_bar=False,
                )
            else:
                v_scores = client.score_variants(
                    intervals=iv_list, variants=var_list,
                    variant_scorers=scorers, organism=org_enum, progress_bar=False,
                )
        result["variant_scores"] = _tidy_anndata_scores(v_scores, vs_mod, max_rows=1000)

    elif mode == "ism":
        assert interval_meta is not None and ism_meta is not None
        if vs_mod is None or not hasattr(client, "score_ism_variants"):
            raise RuntimeError("score_ism_variants is unavailable in the installed alphagenome client.")
        scorer_key = str(ism_scorer or "DNASE").strip().upper()
        scorers = _resolve_variant_scorers(vs_mod, org_enum, [scorer_key])[:1]
        iv = genome.Interval(
            chromosome=interval_meta["chromosome"],
            start=interval_meta["start"],
            end=interval_meta["end"],
            strand=interval_meta.get("strand", "."),
        )
        ism_iv = genome.Interval(
            chromosome=ism_meta["chromosome"],
            start=ism_meta["start"],
            end=ism_meta["end"],
            strand=ism_meta.get("strand", "."),
        )
        iv_variant = None
        if variants_meta:
            v0 = variants_meta[0]
            iv_variant = genome.Variant(
                chromosome=v0["chromosome"],
                position=v0["position"],
                reference_bases=v0["reference_bases"],
                alternate_bases=v0["alternate_bases"],
            )
            result["variant"] = v0
        if resolved_api_ver == "v2":
            raw_ism = client.score_ism_variants(
                interval=iv, ism_interval=ism_iv, condition=v2_condition,
                variant_scorers=scorers, interval_variant=iv_variant, organism=org_enum, progress_bar=False,
            )
        else:
            raw_ism = client.score_ism_variants(
                interval=iv, ism_interval=ism_iv,
                variant_scorers=scorers, interval_variant=iv_variant, organism=org_enum, progress_bar=False,
            )
        result["interval"] = interval_meta
        result["ism"] = _summarize_ism_output(raw_ism, ism_meta, ism_mod, scorer_name=scorer_key)

    elif mode == "gradients":
        if not hasattr(client, "predict_interval_gradients"):
            raise RuntimeError("predict_interval_gradients requires AlphaGenome API v2.")
        grad_key = str(gradient_output or "RNA_SEQ").strip().upper()
        if not hasattr(dna_client.OutputType, grad_key):
            grad_key = "RNA_SEQ"
        grad_enum = getattr(dna_client.OutputType, grad_key)
        raw_grad = client.predict_interval_gradients(
            gene_id=clean_gene_id,
            organism=org_enum,
            requested_output=grad_enum,
            sequence_length=effective_len,
            condition=v2_condition,
        )
        grad_summary = _summarize_gradients_output(raw_grad)
        result["gene_id"] = clean_gene_id
        if grad_summary.get("interval"):
            result["interval"] = grad_summary["interval"]
        result["gradients"] = grad_summary

    if derived_outputs:
        result["derived_outputs"] = derived_outputs
        if mode not in ("variant", "score_variant") or (
            "variant_scores" not in result and "variant_scores_warning" not in result
        ):
            note = (
                "Polyadenylation is a variant-effect score (paQTL, derived from RNA-seq): it is only computed in "
                "Variant mode with quantitative scoring enabled, or in Batch Variant Scoring."
            )
            result["warning"] = f"{result['warning']} {note}" if result.get("warning") else note

    result["elapsed_seconds"] = round(time.monotonic() - t0, 3)
    return result


# ---------------------------------------------------------------------------
# Export helpers (TSV, BedGraph, BED6, and headless summary PNG)
# ---------------------------------------------------------------------------
def build_variant_scores_tsv(output: Dict[str, Any]) -> Optional[str]:
    vs = output.get("variant_scores") or output.get("interval_scores") or {}
    rows = vs.get("rows") or []
    if not rows:
        return None
    preferred = [
        "variant_id", "variant", "scored_interval", "gene_name", "gene_id", "gene_strand",
        "output_type", "variant_scorer", "track_name", "track_strand", "biosample_name",
        "ontology_curie", "Assay title", "raw_score", "quantile_score",
    ]
    seen = set()
    cols: List[str] = []
    for k in preferred:
        if any(k in r for r in rows):
            cols.append(k)
            seen.add(k)
    for r in rows:
        for k in r.keys():
            if k not in seen:
                cols.append(k)
                seen.add(k)
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=cols, delimiter="\t", extrasaction="ignore")
    writer.writeheader()
    for r in rows:
        writer.writerow({k: r.get(k, "") for k in cols})
    return buf.getvalue()


def build_tracks_bedgraph(output: Dict[str, Any], *, max_tracks_per_mod: int = 4) -> Optional[str]:
    """Generate a UCSC/IGV-compatible BedGraph file from binned genomic track predictions."""
    track_groups = output.get("reference_tracks") or output.get("tracks") or {}
    if not isinstance(track_groups, dict):
        return None
    iv_default = output.get("interval") or {}
    lines: List[str] = []
    for mod, mdata in track_groups.items():
        if not isinstance(mdata, dict) or mdata.get("kind", "tracks") != "tracks":
            continue
        iv = mdata.get("interval") or iv_default
        chrom = iv.get("chromosome")
        if not chrom:
            continue
        start = int(iv.get("start", 0))
        end = int(iv.get("end", start + int(output.get("sequence_length") or 16384)))
        span = max(1, end - start)
        for tr in (mdata.get("tracks") or [])[:max_tracks_per_mod]:
            prof = tr.get("diff_binned_profile") or tr.get("binned_profile") or []
            if not prof:
                continue
            label = tr.get("name") or tr.get("biosample_name") or f"{mod}_track_{tr.get('track_index', 0)}"
            suffix = " (Alt-Ref)" if tr.get("diff_binned_profile") else ""
            safe_name = re.sub(r'["\r\n]+', " ", f"AlphaGenome {mod} {label}{suffix}")[:80]
            lines.append(f'track type=bedGraph name="{safe_name}" description="{safe_name}"')
            n = len(prof)
            for idx, val in enumerate(prof):
                b0 = start + (idx * span) // n
                b1 = max(b0 + 1, start + ((idx + 1) * span) // n)
                lines.append(f"{chrom}\t{b0}\t{b1}\t{val}")
    return ("\n".join(lines) + "\n") if lines else None


def build_junctions_bed(output: Dict[str, Any]) -> Optional[str]:
    """Generate a BED6 file of predicted splice junctions when SPLICE_JUNCTIONS is present."""
    track_groups = output.get("reference_tracks") or output.get("tracks") or {}
    jmod = track_groups.get("SPLICE_JUNCTIONS") if isinstance(track_groups, dict) else None
    if not isinstance(jmod, dict):
        return None
    juncs = jmod.get("junctions") or []
    if not juncs:
        return None
    lines = ['track name="AlphaGenome Splice Junctions" description="Predicted splice junctions"']
    for idx, j in enumerate(juncs, 1):
        chrom = j.get("chromosome") or (output.get("interval") or {}).get("chromosome") or "chr1"
        name = f"junc_{idx}_{j.get('biosample_name') or j.get('name') or 'track'}".replace(" ", "_")
        score = j.get("delta") if j.get("delta") is not None else j.get("score", 0.0)
        strand = j.get("strand") if j.get("strand") in ("+", "-") else "."
        lines.append(f"{chrom}\t{int(j['start'])}\t{int(j['end'])}\t{name}\t{score}\t{strand}")
    return "\n".join(lines) + "\n"


def build_ism_tsv(output: Dict[str, Any]) -> Optional[str]:
    ism_data = output.get("ism")
    if not isinstance(ism_data, dict) or not ism_data.get("matrix"):
        return None
    iv = ism_data.get("ism_interval") or {}
    chrom = iv.get("chromosome", "")
    start = int(iv.get("start", 0))
    ref_seq = ism_data.get("reference_sequence") or ""
    lines = ["chromosome\tposition_1based\tref_base\tA\tC\tG\tT\timportance"]
    for i, row in enumerate(ism_data["matrix"]):
        ref_b = ref_seq[i] if i < len(ref_seq) else "N"
        imp = (ism_data.get("position_importance") or [0.0] * len(ism_data["matrix"]))[i]
        lines.append(f"{chrom}\t{start + i + 1}\t{ref_b}\t{row[0]}\t{row[1]}\t{row[2]}\t{row[3]}\t{imp}")
    return "\n".join(lines) + "\n"


def render_summary_plot_png(output: Dict[str, Any]) -> Optional[bytes]:
    """Render a clean headless matplotlib summary figure (tracks / Ref vs Alt / ISM / Gradients)."""
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        import numpy as np
    except Exception:  # noqa: BLE001
        return None

    try:
        panels: List[Tuple[str, Any]] = []
        track_groups = output.get("reference_tracks") or output.get("tracks") or {}
        if isinstance(track_groups, dict):
            for mod, mdata in track_groups.items():
                if not isinstance(mdata, dict):
                    continue
                if mdata.get("kind", "tracks") == "tracks" and (mdata.get("tracks") or []):
                    panels.append((mod, mdata))
                if len(panels) >= 4:
                    break

        ism_data = output.get("ism")
        grad_data = output.get("gradients")

        if not panels and not ism_data and not grad_data:
            return None

        n_rows = len(panels) + (1 if ism_data else 0) + (1 if grad_data else 0)
        fig, axes = plt.subplots(n_rows, 1, figsize=(10.5, max(2.6, 2.2 * n_rows)), dpi=140)
        if n_rows == 1:
            axes = [axes]
        fig.patch.set_facecolor("#0f172a")
        ax_idx = 0
        var_pos = (output.get("variant") or {}).get("position")

        for mod, mdata in panels:
            ax = axes[ax_idx]
            ax_idx += 1
            ax.set_facecolor("#111827")
            tr = mdata["tracks"][0]
            ref_p = tr.get("zoom_ref_profile") or tr.get("binned_profile") or []
            alt_p = tr.get("zoom_alt_profile") or tr.get("alt_binned_profile")
            iv = mdata.get("zoom_interval") if tr.get("zoom_ref_profile") else (mdata.get("interval") or output.get("interval"))
            n = len(ref_p)
            xs = np.linspace(iv["start"], iv["end"], n) if (iv and n > 1) else np.arange(n)
            ax.plot(xs, ref_p, color="#38bdf8", lw=1.4, label="Reference" if alt_p else "Prediction")
            if alt_p and len(alt_p) == n:
                ax.plot(xs, alt_p, color="#fb7185", lw=1.3, alpha=0.9, label="Alternate")
            if var_pos and iv and iv["start"] <= var_pos <= iv["end"]:
                ax.axvline(var_pos, color="#f59e0b", ls="--", lw=1.1, alpha=0.85)
            lbl = tr.get("biosample_name") or tr.get("name") or mod
            ax.set_title(f"{mod} — {lbl}", color="#f8fafc", fontsize=10, loc="left")
            ax.tick_params(colors="#94a3b8", labelsize=8)
            for sp in ax.spines.values():
                sp.set_color("#334155")
            if alt_p:
                ax.legend(loc="upper right", fontsize=8, facecolor="#0f172a", edgecolor="#334155", labelcolor="#e2e8f0")

        if ism_data and ism_data.get("matrix"):
            ax = axes[ax_idx]
            ax_idx += 1
            mat = np.asarray(ism_data["matrix"], dtype=float).T
            vmax = max(1e-4, float(np.abs(mat).max()))
            ax.imshow(mat, aspect="auto", cmap="RdBu_r", vmin=-vmax, vmax=vmax)
            ax.set_yticks([0, 1, 2, 3])
            ax.set_yticklabels(["A", "C", "G", "T"], color="#f8fafc", fontsize=8)
            ax.set_title(f"ISM Attribution ({ism_data.get('scorer', 'DNASE')})", color="#f8fafc", fontsize=10, loc="left")
            ax.tick_params(colors="#94a3b8", labelsize=8)

        if grad_data and grad_data.get("binned_saliency"):
            ax = axes[ax_idx]
            ax.set_facecolor("#111827")
            sal = grad_data["binned_saliency"]
            iv = grad_data.get("interval")
            xs = np.linspace(iv["start"], iv["end"], len(sal)) if (iv and len(sal) > 1) else np.arange(len(sal))
            ax.fill_between(xs, sal, color="#a855f7", alpha=0.55)
            ax.plot(xs, sal, color="#c084fc", lw=1.2)
            ax.set_title(f"Input Gradients — {output.get('gene_id', '')} ({grad_data.get('output_type', '')})", color="#f8fafc", fontsize=10, loc="left")
            ax.tick_params(colors="#94a3b8", labelsize=8)
            for sp in ax.spines.values():
                sp.set_color("#334155")

        fig.tight_layout()
        buf = io.BytesIO()
        fig.savefig(buf, format="png", facecolor=fig.get_facecolor())
        plt.close(fig)
        return buf.getvalue()
    except Exception as exc:  # noqa: BLE001
        logger.debug("AlphaGenome summary plot skipped: %s", exc)
        return None


def _build_job_artifacts(output: Dict[str, Any], job_prefix: str) -> List[Dict[str, Any]]:
    artifacts: List[Dict[str, Any]] = []

    tsv_scores = build_variant_scores_tsv(output)
    if tsv_scores:
        artifacts.append({
            "filename": f"alphagenome_{job_prefix}_scores.tsv",
            "display_name": "Variant / Interval Scores (TSV)",
            "type": "tsv",
            "content_b64": base64.b64encode(tsv_scores.encode("utf-8")).decode("ascii"),
        })

    bg = build_tracks_bedgraph(output)
    if bg:
        artifacts.append({
            "filename": f"alphagenome_{job_prefix}_tracks.bedgraph",
            "display_name": "Genomic Tracks (BedGraph / IGV)",
            "type": "bedgraph",
            "content_b64": base64.b64encode(bg.encode("utf-8")).decode("ascii"),
        })

    jbed = build_junctions_bed(output)
    if jbed:
        artifacts.append({
            "filename": f"alphagenome_{job_prefix}_junctions.bed",
            "display_name": "Splice Junctions (BED)",
            "type": "bed",
            "content_b64": base64.b64encode(jbed.encode("utf-8")).decode("ascii"),
        })

    ism_tsv = build_ism_tsv(output)
    if ism_tsv:
        artifacts.append({
            "filename": f"alphagenome_{job_prefix}_ism.tsv",
            "display_name": "ISM Attribution Matrix (TSV)",
            "type": "tsv",
            "content_b64": base64.b64encode(ism_tsv.encode("utf-8")).decode("ascii"),
        })

    png_bytes = render_summary_plot_png(output)
    if png_bytes:
        artifacts.append({
            "filename": f"alphagenome_{job_prefix}_summary.png",
            "display_name": "Regulatory Track Summary Plot (PNG)",
            "type": "image",
            "content_b64": base64.b64encode(png_bytes).decode("ascii"),
        })

    return artifacts


def process_alphagenome_job(job: Dict[str, Any], worker_id: str = "alphagenome-worker") -> Dict[str, Any]:
    """Process one AlphaGenome job (called by inprocess_runner or standalone worker)."""
    job_id = str(job.get("job_id") or "unknown")
    params = job.get("params") or job.get("custom_params") or {}
    if not isinstance(params, dict):
        params = {}

    sequence = str(job.get("sequence") or params.get("sequence") or "").strip()
    mode = str(params.get("prediction_mode") or "sequence").strip().lower()
    if mode == "sequence" and not sequence:
        if params.get("gene_id"):
            mode = "gradients"
        elif params.get("variant_str") or params.get("variant_position") not in (None, ""):
            mode = "variant"
        elif params.get("interval_str") or params.get("chromosome"):
            mode = "interval"

    try:
        output = call_alphagenome_api(
            prediction_mode=mode,
            api_version=params.get("api_version") or "auto",
            model_version=str(params.get("model_version") or ""),
            sequence=sequence,
            alt_sequence=str(params.get("alt_sequence") or ""),
            organism=params.get("organism") or "HOMO_SAPIENS",
            sequence_length=params.get("sequence_length") or 16384,
            requested_outputs=params.get("requested_outputs"),
            ontology_terms=params.get("ontology_terms"),
            condition=str(params.get("condition") or ""),
            strand=params.get("strand") or "all",
            observed_only=params.get("observed_only", False),
            interval_str=str(params.get("interval_str") or ""),
            variant_str=str(params.get("variant_str") or ""),
            chromosome=str(params.get("chromosome") or ""),
            interval_start=params.get("interval_start"),
            interval_end=params.get("interval_end"),
            variant_position=params.get("variant_position"),
            reference_bases=str(params.get("reference_bases") or ""),
            alternate_bases=str(params.get("alternate_bases") or ""),
            run_variant_scorers=params.get("run_variant_scorers", True),
            variant_scorers=params.get("variant_scorers"),
            run_interval_scorers=params.get("run_interval_scorers", False),
            ism_interval=str(params.get("ism_interval") or ""),
            ism_width=params.get("ism_width", 32),
            ism_scorer=str(params.get("ism_scorer") or "DNASE"),
            gene_id=str(params.get("gene_id") or ""),
            gradient_output=str(params.get("gradient_output") or "RNA_SEQ"),
            zoom_bp=params.get("zoom_bp", 4096),
        )
        encoded = base64.b64encode(json.dumps(output, indent=2).encode("utf-8")).decode("ascii")
        tracks = output.get("reference_tracks") or output.get("tracks") or {}
        job_prefix = job_id[:8]
        artifacts = _build_job_artifacts(output, job_prefix)
        v_scores = output.get("variant_scores") or {}
        return {
            "status": "success",
            "job_id": job_id,
            "worker_id": worker_id,
            "output_file_content": encoded,
            "output_filename": f"alphagenome_{job_prefix}.json",
            "artifacts": artifacts,
            "metrics": {
                "model": "alphagenome",
                "backend": output.get("backend"),
                "api_version": output.get("api_version"),
                "mode": output.get("mode"),
                "organism": output.get("organism"),
                "sequence_length": output.get("sequence_length"),
                "modalities_returned": sorted(tracks.keys()) if isinstance(tracks, dict) else [],
                "variant_scores_count": v_scores.get("total_scores", 0),
                "artifacts_count": len(artifacts),
                "elapsed_seconds": output.get("elapsed_seconds"),
            },
        }
    except Exception as exc:  # noqa: BLE001
        logger.error("AlphaGenome job %s failed: %s", job_id, exc)
        return {
            "status": "error",
            "job_id": job_id,
            "worker_id": worker_id,
            "message": str(exc),
        }
