"""AlphaGenome 2 regulatory genomics worker (Google DeepMind API v2 & self-hosted container).

Aligned with the official AlphaGenome 2 User Guides
(https://www.alphagenomedocs.com/user_guides/index.html) and defaults to
**AlphaGenome 2 (`alphagenome.models.v2`)** across all hosted API calls, with
explicit legacy v1 fallback and self-hosted Model Library container support.

Supported analysis modes:
- ``variant``: Paired reference vs alternate tracks (with indel alignment, zoomed
  variant window, and multi-condition support) + official quantitative ``score_variant``
  tidy scores (including CpG methylation, paQTL polyadenylation, and single-cell scorers).
- ``score_variant``: Fast quantitative variant scoring (single or multi-line batch
  across one or multiple conditions via ``score_variant`` / ``score_variants``).
- ``interval``: Endogenous reference genomic interval prediction (+ optional
  customizable ``score_interval`` gene-mask scoring).
- ``sequence``: Custom or synthetic DNA prediction (single or paired REF vs ALT,
  auto-padded to 16 kb–1 Mb) across one or multiple biological conditions.
- ``ism``: In silico mutagenesis (``score_ism_variants`` + ``ism.ism_matrix`` 4xL
  nucleotide contribution matrix).
- ``gradients`` (AlphaGenome 2): Enhancer-to-gene signed & absolute input gradients
  centered on target Ensembl gene(s)' median TSS (``predict_interval_gradients``)
  with Gaussian-smoothed candidate enhancer calling (``enhancer_scoring``).
- ``encode_cells`` (AlphaGenome 2): Single-cell RNA-seq autoencoder latent embeddings
  (``encode_cells``) with 2D PCA projection and per-cell QC statistics.

AlphaGenome 2 expression conditioning (``cell_conditioning`` via raw UMI ``AnnData``
/ CSV / TSV / JSON + ``cell_condition_name``) is supported across prediction, scoring,
ISM, and gradient modes, unlocking ``SC_GENE_EXPRESSION_DENOISED`` and ``CELL_EMBEDDINGS``.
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


def _import_dna_client_and_genome(api_version: str = "v2") -> Tuple[Any, Any]:
    """Import ``(dna_client, genome)`` for v2 (default) or v1 across alphagenome 2.x and 0.x/1.x."""
    from alphagenome.data import genome  # type: ignore

    ver = str(api_version or "v2").strip().lower()
    if ver in ("v2", "2", "auto"):
        from alphagenome.models.v2 import dna_client  # type: ignore
        return dna_client, genome

    try:
        from alphagenome.models.v1 import dna_client  # type: ignore
    except ImportError:
        from alphagenome.models import dna_client  # type: ignore
    return dna_client, genome


def _import_scorers(api_version: str = "v2") -> Tuple[Any, Any, Any]:
    """Import ``(variant_scorers, interval_scorers, ism_mod)`` for the given API version."""
    ver = str(api_version or "v2").strip().lower()
    ism_mod = None
    try:
        from alphagenome.interpretation import ism as ism_mod  # type: ignore
    except ImportError:
        ism_mod = None

    if ver in ("v2", "2", "auto"):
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


def ensure_alphagenome_client(*, auto_install: bool = True, api_version: str = "v2") -> Tuple[Any, Any]:
    """Import ``(dna_client, genome)`` from ``alphagenome`` (defaulting to AlphaGenome 2 / v2),
    auto-installing via pip if absent.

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
DEFAULT_API_VERSION = "v2"
SUPPORTED_MODEL_VERSIONS: Tuple[str, ...] = ("ALL_FOLDS", "FOLD_1")
MAX_CONDITIONS_PER_JOB = 8
MAX_VARIANT_SCORERS_V2 = 23
MAX_CONDITIONING_CELLS = 256
MAX_ENCODE_CELLS = 1000

DEFAULT_V2_CONDITIONS: Dict[str, str] = {
    "HOMO_SAPIENS": "EFO:0002067",       # K562 (broadest observed bulk/epigenomic/3D/methylation coverage)
    "MUS_MUSCULUS": "UBERON:0002107",    # Liver (rich observed tracks in mouse mm10)
}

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

CELL_CONDITIONING_ONLY_OUTPUT_TYPES: Tuple[str, ...] = (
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
    "encode_cells",
)

SUPPORTED_INTERVAL_SCORER_OUTPUTS: Tuple[str, ...] = (
    "RNA_SEQ",
    "ATAC",
    "CAGE",
    "CHIP_HISTONE",
    "CHIP_TF",
    "DNASE",
    "SPLICE_SITES",
    "SPLICE_SITE_USAGE",
    "SC_GENE_EXPRESSION",
    "SC_ATAC",
    "SC_GENE_EXPRESSION_DENOISED",
    "METHYLATION",
)
SUPPORTED_INTERVAL_SCORER_WIDTHS: Tuple[int, ...] = (501, 2001, 10001, 100001, 200001)
SUPPORTED_INTERVAL_AGGREGATIONS: Tuple[str, ...] = ("MEAN", "SUM")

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

CURATED_ONTOLOGY_PRESETS: List[Dict[str, Any]] = [
    {"curie": "EFO:0002067", "label": "K562 erythroleukemia cells", "biosample_type": "cell_line", "organisms": ["HOMO_SAPIENS"]},
    {"curie": "UBERON:0000178_CL:0001054", "label": "Blood CD14+ monocytes (composite)", "biosample_type": "primary_cell", "organisms": ["HOMO_SAPIENS"]},
    {"curie": "UBERON:0000178_CL:0000084", "label": "Blood T cells (composite)", "biosample_type": "primary_cell", "organisms": ["HOMO_SAPIENS"]},
    {"curie": "UBERON:0000178_CL:0000236", "label": "Blood B cells (composite)", "biosample_type": "primary_cell", "organisms": ["HOMO_SAPIENS"]},
    {"curie": "EFO:0001187", "label": "HepG2 hepatoblastoma cells", "biosample_type": "cell_line", "organisms": ["HOMO_SAPIENS"]},
    {"curie": "EFO:0002784", "label": "GM12878 lymphoblastoid cells", "biosample_type": "cell_line", "organisms": ["HOMO_SAPIENS"]},
    {"curie": "UBERON:0001157", "label": "Transverse colon", "biosample_type": "tissue", "organisms": ["HOMO_SAPIENS"]},
    {"curie": "UBERON:0002107", "label": "Liver", "biosample_type": "tissue", "organisms": ["HOMO_SAPIENS", "MUS_MUSCULUS"]},
    {"curie": "UBERON:0000955", "label": "Brain", "biosample_type": "tissue", "organisms": ["HOMO_SAPIENS", "MUS_MUSCULUS"]},
    {"curie": "UBERON:0002048", "label": "Lung", "biosample_type": "tissue", "organisms": ["HOMO_SAPIENS", "MUS_MUSCULUS"]},
    {"curie": "UBERON:0000948", "label": "Heart", "biosample_type": "tissue", "organisms": ["HOMO_SAPIENS", "MUS_MUSCULUS"]},
    {"curie": "UBERON:0002113", "label": "Kidney", "biosample_type": "tissue", "organisms": ["HOMO_SAPIENS", "MUS_MUSCULUS"]},
    {"curie": "UBERON:0001264", "label": "Pancreas", "biosample_type": "tissue", "organisms": ["HOMO_SAPIENS", "MUS_MUSCULUS"]},
    {"curie": "UBERON:0002106", "label": "Spleen", "biosample_type": "tissue", "organisms": ["HOMO_SAPIENS", "MUS_MUSCULUS"]},
    {"curie": "UBERON:0002097", "label": "Skin of body", "biosample_type": "tissue", "organisms": ["HOMO_SAPIENS"]},
    {"curie": "UBERON:0002371_CL:0000037", "label": "Bone marrow HSCs (composite)", "biosample_type": "primary_cell", "organisms": ["HOMO_SAPIENS"]},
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
    has_cell_conditioning: bool = False,
) -> str:
    """Resolve ``v2`` (AlphaGenome 2 default) or explicit ``v1`` legacy fallback.

    AlphaGenome 2 (``v2``) is always used when ``api_version`` is ``v2``, ``auto``, or empty.
    Legacy ``v1`` is only used when explicitly requested via ``api_version='v1'``.
    """
    raw = str(value or DEFAULT_API_VERSION).strip().lower()
    if raw in ("v1", "1"):
        if mode in ("gradients", "encode_cells"):
            raise ValueError(
                f"Mode '{mode}' requires AlphaGenome 2 (API v2). Set api_version='v2' or 'auto'."
            )
        if has_cell_conditioning:
            raise ValueError(
                "Single-cell expression conditioning (`cell_conditioning`) requires AlphaGenome 2 (API v2)."
            )
        bad_v2 = [o for o in outputs if o in V2_ONLY_OUTPUT_TYPES]
        if bad_v2:
            raise ValueError(
                f"Output modalities {', '.join(bad_v2)} require AlphaGenome 2 (API v2). Set api_version='v2' or 'auto'."
            )
        return "v1"
    if raw in ("v2", "2", "auto", ""):
        return "v2"
    raise ValueError(f"Unsupported api_version '{value}'. Supported: v2 (default), auto, v1.")


def normalize_model_version(value: Any) -> str:
    """Normalize AlphaGenome 2 checkpoint selector: ``ALL_FOLDS`` (default) or ``FOLD_1``."""
    raw = str(value or "").strip().upper().replace("-", "_").replace(" ", "_")
    if not raw or raw == "DEFAULT":
        return "ALL_FOLDS"
    if raw not in SUPPORTED_MODEL_VERSIONS:
        raise ValueError(
            f"Unsupported model_version '{value}'. Supported: {', '.join(SUPPORTED_MODEL_VERSIONS)}."
        )
    return raw


_CURIE_PART_RE = re.compile(r"^(?:UBERON|CL|CLO|EFO|NTR):\d{1,10}$", re.IGNORECASE)


def normalize_v2_conditions(
    condition: Any = "",
    ontology_terms: Any = None,
    *,
    organism: str = "HOMO_SAPIENS",
    allow_default: bool = True,
) -> Tuple[List[str], bool]:
    """Parse one or more AlphaGenome 2 reference condition CURIEs (single or composite).

    Returns ``(conditions_list, used_default)``. Each condition may be a single CURIE
    (e.g. ``EFO:0002067``, ``UBERON:0002107``) or an underscore-joined composite CURIE
    (e.g. ``UBERON:0000178_CL:0001054``). Multiple conditions separated by commas,
    semicolons, or newlines are all preserved (up to ``MAX_CONDITIONS_PER_JOB``).
    """
    raw_items: List[str] = []
    for src in (condition, ontology_terms):
        if src is None or src == "":
            continue
        if isinstance(src, str):
            raw_items.extend(part.strip() for part in re.split(r"[,;\n]+", src) if part.strip())
        elif isinstance(src, (list, tuple, set)):
            raw_items.extend(str(part).strip() for part in src if str(part).strip())

    cleaned: List[str] = []
    seen = set()
    for item in raw_items:
        # Canonicalize ontology prefixes to uppercase (e.g. uberon:0002107 -> UBERON:0002107)
        parts = [p.strip() for p in item.split("_") if p.strip()]
        if not parts:
            continue
        norm_parts: List[str] = []
        seen_prefixes = set()
        for part in parts:
            if not _CURIE_PART_RE.match(part):
                raise ValueError(
                    f"Invalid AlphaGenome 2 condition CURIE '{item}'. "
                    "Expected ontology CURIE like 'EFO:0002067', 'UBERON:0002107', "
                    "or composite 'UBERON:0000178_CL:0001054'."
                )
            prefix, local_id = part.split(":", 1)
            prefix_u = prefix.upper()
            if prefix_u in seen_prefixes:
                raise ValueError(
                    f"Duplicate ontology type '{prefix_u}' inside composite condition '{item}'. "
                    "Separate distinct conditions with commas (e.g. 'UBERON:0002107, UBERON:0000955')."
                )
            seen_prefixes.add(prefix_u)
            norm_parts.append(f"{prefix_u}:{int(local_id):07d}")
        norm = "_".join(norm_parts)
        if norm not in seen:
            seen.add(norm)
            cleaned.append(norm)
            if len(cleaned) >= MAX_CONDITIONS_PER_JOB:
                break

    if not cleaned:
        if not allow_default:
            return [], False
        default_cond = DEFAULT_V2_CONDITIONS.get(organism, DEFAULT_V2_CONDITIONS["HOMO_SAPIENS"])
        return [default_cond], True
    return cleaned, False


def parse_gene_ids_input(raw: Any) -> List[str]:
    """Parse one or more Ensembl gene IDs (comma/semicolon/newline/whitespace separated)."""
    if raw is None or raw == "":
        return []
    if isinstance(raw, (list, tuple, set)):
        tokens = [str(x).strip() for x in raw if str(x).strip()]
    else:
        tokens = [t.strip() for t in re.split(r"[,;\s\r\n]+", str(raw)) if t.strip()]
    out: List[str] = []
    seen = set()
    for tok in tokens:
        clean = tok.split(".")[0].upper()
        if clean and clean not in seen:
            seen.add(clean)
            out.append(clean)
    return out


def normalize_requested_outputs(value: Any, *, api_version: str = "v2") -> List[str]:
    if value is None or value == "":
        return ["RNA_SEQ", "DNASE", "ATAC", "CAGE"]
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
    out = normalized or ["RNA_SEQ", "DNASE", "ATAC", "CAGE"]
    if str(api_version or "v2").strip().lower() in ("v2", "2", "auto"):
        # PROCAP is v1-only (AlphaGenome 2 migration guide recommends CAGE instead)
        if out == ["PROCAP"]:
            raise ValueError(
                "PROCAP is only available on legacy AlphaGenome v1. Use CAGE on AlphaGenome 2 (v2), "
                "or explicitly set api_version='v1'."
            )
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
    "biosample_curie",
    "ontology_curie",
    "biosample_name",
    "biosample_type",
    "biosample_life_stage",
    "Assay title",
    "transcription_factor",
    "histone_mark",
    "splice_site_type",
    "suspension_type",
    "endedness",
    "genetically_modified",
    "cellxgene_dataset_id",
    "paper_doi",
    "data_pipeline",
    "gtex_tissue",
    "imputation_mode",
    "data_source",
)


def _copy_meta_fields(row: Dict[str, Any], target: Dict[str, Any], *, condition_fallback: str = "") -> None:
    for key in _TRACK_META_KEYS:
        if key in row and row[key] is not None:
            val = row[key]
            if isinstance(val, bool):
                target[key] = val
                continue
            if isinstance(val, float) and math.isnan(val):
                continue
            s = str(val).strip()
            if s and s.lower() != "nan":
                target[key] = s
    # Keep v2 biosample_curie and v1 ontology_curie synchronized for unified downstream rendering
    curie = target.get("biosample_curie") or target.get("ontology_curie") or condition_fallback
    if curie:
        target["biosample_curie"] = curie
        target["ontology_curie"] = curie


def _summarize_junction_data(
    jdata: Any,
    *,
    alt_jdata: Any = None,
    max_junctions: int = 80,
    condition_label: str = "",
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
            _copy_meta_fields(meta_rows[best_track_idx], entry, condition_fallback=condition_label)
        elif condition_label:
            entry["biosample_curie"] = condition_label
            entry["ontology_curie"] = condition_label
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
    max_genes: int = 120,
    condition_label: str = "",
) -> Dict[str, Any]:
    """Summarize AlphaGenome 2 ``GeneExpressionData`` (per-gene CPM predictions with genomic coords)."""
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
        max_cpm = float(mat[i].max()) if (is_np and mat.size and i < mat.shape[0]) else ref_cpm
        entry: Dict[str, Any] = {
            "gene_id": str(gmeta.get("gene_id") or gmeta.get("Gene ID") or f"gene_{i}"),
            "gene_name": str(gmeta.get("gene_name") or gmeta.get("name") or gmeta.get("gene_id") or f"gene_{i}"),
            "strand": str(gmeta.get("strand") or "."),
            "cpm": round(ref_cpm, 5),
            "max_cpm": round(max_cpm, 5),
        }
        if gmeta.get("gene_type"):
            entry["gene_type"] = str(gmeta["gene_type"])
        chrom = gmeta.get("Chromosome") or gmeta.get("chromosome")
        gstart = gmeta.get("Start") if gmeta.get("Start") is not None else gmeta.get("start")
        gend = gmeta.get("End") if gmeta.get("End") is not None else gmeta.get("end")
        if chrom:
            entry["chromosome"] = str(chrom)
        if gstart is not None:
            try:
                entry["start"] = int(gstart)
            except (TypeError, ValueError):
                pass
        if gend is not None:
            try:
                entry["end"] = int(gend)
            except (TypeError, ValueError):
                pass
        if condition_label:
            entry["condition"] = condition_label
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

    clean_tracks: List[Dict[str, Any]] = []
    for r in track_rows[:24]:
        tr_d: Dict[str, Any] = {}
        _copy_meta_fields(r, tr_d, condition_fallback=condition_label)
        if tr_d:
            clean_tracks.append(tr_d)

    return {
        "kind": "gene_expression",
        "shape": list(shape),
        "num_genes": n_genes,
        "num_tracks": n_tracks,
        "tracks": clean_tracks,
        "genes_returned": min(len(genes_out), max_genes),
        "genes": genes_out[:max_genes],
    }


def _summarize_contact_maps(
    track: Any,
    *,
    alt_track: Any = None,
    max_tracks: int = 8,
    matrix_bins: int = 48,
    interval_meta: Optional[Dict[str, Any]] = None,
    condition_label: str = "",
) -> Dict[str, Any]:
    """Summarize 3D ``CONTACT_MAPS`` ``TrackData`` preserving genuine 2D (L, L) matrices + distance decay."""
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
        # Compute simple diagonal insulation / local contact profile along the diagonal
        diag_profile: List[float] = []
        if mat_ds:
            n_b = len(mat_ds)
            for k in range(n_b):
                w0, w1 = max(0, k - 2), min(n_b, k + 3)
                vals = [mat_ds[r][c] for r in range(w0, w1) for c in range(w0, w1) if r != c]
                diag_profile.append(round(sum(vals) / len(vals), 4) if vals else round(mat_ds[k][k], 4))

        info: Dict[str, Any] = {
            "track_index": idx,
            "min": round(float(sub.min()) if sub.size else 0.0, 5),
            "max": round(float(sub.max()) if sub.size else 0.0, 5),
            "mean": round(float(sub.mean()) if sub.size else 0.0, 5),
            "matrix_bins": len(mat_ds),
            "matrix": mat_ds,
            "insulation_profile": diag_profile,
        }
        if alt_sub is not None and alt_sub.shape == sub.shape:
            diff_sub = alt_sub - sub
            info["alt_matrix"] = _downsample_2d(alt_sub, size=matrix_bins)
            info["diff_matrix"] = _downsample_2d(diff_sub, size=matrix_bins)
            info["max_abs_diff"] = round(float(abs(diff_sub).max()) if diff_sub.size else 0.0, 5)
            info["mean_abs_diff"] = round(float(abs(diff_sub).mean()) if diff_sub.size else 0.0, 5)
            info["signed_mean_diff"] = round(float(diff_sub.mean()) if diff_sub.size else 0.0, 5)
        if idx < len(meta_rows):
            _copy_meta_fields(meta_rows[idx], info, condition_fallback=condition_label)
        elif condition_label:
            info["biosample_curie"] = condition_label
            info["ontology_curie"] = condition_label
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


def _summarize_cell_embeddings(
    embeddings: Any,
    *,
    adata: Any = None,
    condition_name: str = "",
    max_cells: int = 500,
) -> Dict[str, Any]:
    """Summarize AlphaGenome 2 single-cell latent embeddings with 2D PCA projection & per-cell QC."""
    arr, shape = _to_float_ndarray(embeddings)
    try:
        import numpy as np  # type: ignore

        is_np = isinstance(arr, np.ndarray)
    except Exception:  # noqa: BLE001
        is_np = False

    if not is_np or arr.size == 0:
        return {"kind": "cell_embeddings", "num_cells": 0, "latent_dim": 0, "cells": []}

    if arr.ndim == 1:
        arr = arr[None, :]
    elif arr.ndim > 2:
        arr = arr.reshape(-1, arr.shape[-1])

    n_cells, latent_dim = int(arr.shape[0]), int(arr.shape[1])

    # Pure-numpy centered SVD for 2D PCA coordinates
    centered = arr - arr.mean(axis=0, keepdims=True)
    pc1 = [0.0] * n_cells
    pc2 = [0.0] * n_cells
    var_exp = [0.0, 0.0]
    if n_cells >= 2 and latent_dim >= 2:
        try:
            u, s, _vt = np.linalg.svd(centered, full_matrices=False)
            total_var = float(np.sum(s ** 2)) or 1.0
            coords = u[:, :2] * s[:2]
            pc1 = [round(float(x), 5) for x in coords[:, 0]]
            pc2 = [round(float(x), 5) for x in coords[:, 1]]
            var_exp = [
                round(float((s[0] ** 2) / total_var) * 100.0, 2) if len(s) > 0 else 0.0,
                round(float((s[1] ** 2) / total_var) * 100.0, 2) if len(s) > 1 else 0.0,
            ]
        except Exception:  # noqa: BLE001
            pass

    norms = [round(float(np.linalg.norm(arr[i])), 5) for i in range(n_cells)]

    # Pull optional per-cell metadata / QC from AnnData
    obs_names: List[str] = []
    labels: List[str] = []
    total_umis: List[Optional[int]] = [None] * n_cells
    detected_genes: List[Optional[int]] = [None] * n_cells
    num_genes = 0
    if adata is not None:
        try:
            num_genes = int(adata.shape[1])
            obs_names = [str(x) for x in list(adata.obs_names)[:n_cells]]
            obs_df = getattr(adata, "obs", None)
            if obs_df is not None and hasattr(obs_df, "columns"):
                for cand in ("cell_type", "celltype", "label", "cluster", "condition", "group", "biosample"):
                    if cand in obs_df.columns:
                        labels = [str(v) for v in list(obs_df[cand])[:n_cells]]
                        break
            x_mat = getattr(adata, "X", None)
            if x_mat is not None:
                import scipy.sparse  # type: ignore

                if scipy.sparse.issparse(x_mat):
                    umi_arr = np.asarray(x_mat.sum(axis=1)).ravel()
                    det_arr = np.asarray((x_mat > 0).sum(axis=1)).ravel()
                else:
                    dense = np.asarray(x_mat)
                    umi_arr = dense.sum(axis=1)
                    det_arr = (dense > 0).sum(axis=1)
                total_umis = [int(umi_arr[i]) for i in range(min(n_cells, len(umi_arr)))]
                detected_genes = [int(det_arr[i]) for i in range(min(n_cells, len(det_arr)))]
        except Exception:  # noqa: BLE001
            pass

    cells_out: List[Dict[str, Any]] = []
    group_counts: Dict[str, int] = {}
    for i in range(min(n_cells, max_cells)):
        cid = obs_names[i] if i < len(obs_names) else f"cell_{i + 1}"
        lbl = labels[i] if i < len(labels) else (condition_name or "cell")
        group_counts[lbl] = group_counts.get(lbl, 0) + 1
        rec: Dict[str, Any] = {
            "cell_index": i,
            "cell_id": cid,
            "label": lbl,
            "pc1": pc1[i],
            "pc2": pc2[i],
            "embedding_norm": norms[i],
            "embedding_preview": [round(float(v), 5) for v in arr[i, : min(16, latent_dim)]],
        }
        if i < len(total_umis) and total_umis[i] is not None:
            rec["total_umi"] = total_umis[i]
        if i < len(detected_genes) and detected_genes[i] is not None:
            rec["detected_genes"] = detected_genes[i]
        cells_out.append(rec)

    # Mean pairwise cosine similarity (diagnostic of biological heterogeneity)
    mean_cosine = None
    if n_cells >= 2:
        try:
            sample = arr[: min(n_cells, 128)]
            row_n = np.linalg.norm(sample, axis=1, keepdims=True)
            row_n = np.where(row_n == 0, 1.0, row_n)
            unit = sample / row_n
            sim = unit @ unit.T
            off_diag = sim[~np.eye(sim.shape[0], dtype=bool)]
            if off_diag.size:
                mean_cosine = round(float(off_diag.mean()), 4)
        except Exception:  # noqa: BLE001
            pass

    return {
        "kind": "cell_embeddings",
        "condition_name": condition_name or "",
        "shape": [n_cells, latent_dim],
        "num_cells": n_cells,
        "latent_dim": latent_dim,
        "num_genes": num_genes,
        "variance_explained_pc1": var_exp[0],
        "variance_explained_pc2": var_exp[1],
        "mean_pairwise_cosine": mean_cosine,
        "groups": group_counts,
        "cells_returned": len(cells_out),
        "cells": cells_out,
    }


def _load_cell_conditioning_anndata(
    *,
    cell_conditioning_path: str = "",
    cell_conditioning_json: Any = None,
    max_cells: int = MAX_CONDITIONING_CELLS,
) -> Tuple[Any, Dict[str, Any]]:
    """Load and validate raw single-cell UMI counts into an ``anndata.AnnData`` for AlphaGenome 2.

    Supports:
    - ``.h5ad`` file path
    - ``.csv`` / ``.tsv`` file path (cells × ENSG genes OR ENSG genes × cells auto-detected)
    - ``.json`` file path or inline JSON string/dict/list:
      * ``{"ENSG00000188157": 12, ...}`` (single cell)
      * ``[{"cell_id": "c1", "label": "T_cell", "counts": {"ENSG...": 12}}, ...]``
      * ``[{"ENSG...": 12, ...}, ...]`` (list of cells)
      * ``{"genes": ["ENSG..."], "counts": [[12, ...]], "cell_ids": [...], "labels": [...]}``
    """
    import anndata  # type: ignore
    import numpy as np  # type: ignore
    import pandas as pd  # type: ignore
    import scipy.sparse  # type: ignore

    ensg_re = re.compile(r"^ENS[A-Z]*G\d{11}$")

    def _clean_gid(g: Any) -> str:
        return str(g or "").strip().split(".")[0].upper()

    adata = None
    source_desc = ""
    path = str(cell_conditioning_path or "").strip()

    if path:
        if not os.path.isfile(path):
            raise ValueError(f"Single-cell conditioning file not found: {os.path.basename(path)}")
        lower = path.lower()
        source_desc = os.path.basename(path)
        if lower.endswith(".h5ad"):
            adata = anndata.read_h5ad(path)
        elif lower.endswith(".json"):
            with open(path, "r", encoding="utf-8") as fh:
                cell_conditioning_json = json.load(fh)
        else:
            sep = "\t" if lower.endswith((".tsv", ".txt")) else ","
            df = pd.read_csv(path, sep=sep, index_col=0)
            col_hits = sum(1 for c in df.columns[:50] if ensg_re.match(_clean_gid(c)))
            idx_hits = sum(1 for idx_v in df.index[:50] if ensg_re.match(_clean_gid(idx_v)))
            if idx_hits > col_hits:
                df = df.T
            # Extract optional non-ENSG metadata columns (like cell_type / label)
            gene_cols = [c for c in df.columns if ensg_re.match(_clean_gid(c))]
            meta_cols = [c for c in df.columns if c not in gene_cols]
            if not gene_cols:
                raise ValueError(
                    "Single-cell CSV/TSV must contain Ensembl gene IDs (ENSG...) as column or row names."
                )
            obs_df = df[meta_cols].copy() if meta_cols else pd.DataFrame(index=df.index.map(str))
            obs_df.index = df.index.map(str)
            x_arr = np.nan_to_num(df[gene_cols].to_numpy(dtype=np.float64), nan=0.0)
            adata = anndata.AnnData(
                X=scipy.sparse.csr_matrix(np.rint(x_arr).astype(np.int32)),
                obs=obs_df,
                var=pd.DataFrame(index=[_clean_gid(c) for c in gene_cols]),
            )

    if adata is None and cell_conditioning_json not in (None, ""):
        source_desc = source_desc or "inline_json"
        raw_obj = cell_conditioning_json
        if isinstance(raw_obj, str):
            raw_txt = raw_obj.strip()
            try:
                raw_obj = json.loads(raw_txt)
            except json.JSONDecodeError:
                # Also accept simple 2-column TSV/CSV pasted text (ENSG... <tab/comma/space> count)
                pairs: Dict[str, int] = {}
                for ln in raw_txt.splitlines():
                    s = ln.strip()
                    if not s or s.startswith("#"):
                        continue
                    parts = re.split(r"[\t,;\s]+", s)
                    if len(parts) >= 2 and ensg_re.match(_clean_gid(parts[0])):
                        pairs[_clean_gid(parts[0])] = int(round(float(parts[1])))
                if not pairs:
                    raise ValueError(
                        "Invalid cell_conditioning_json: provide JSON ({'ENSG...': count}, list of cell dicts, "
                        "or {'genes': [...], 'counts': [[...]]}) or 'ENSG... <count>' lines."
                    )
                raw_obj = pairs

        if isinstance(raw_obj, dict) and "genes" in raw_obj and ("counts" in raw_obj or "cells" in raw_obj):
            genes = [_clean_gid(g) for g in raw_obj["genes"]]
            if "cells" in raw_obj and isinstance(raw_obj["cells"], list):
                c_list = [c for c in raw_obj["cells"] if isinstance(c, dict)]
                cell_ids = [str(c.get("cell_id") or c.get("id") or f"cell_{i + 1}") for i, c in enumerate(c_list)]
                labels = [str(c.get("label") or c.get("cell_type") or "cell") for c in c_list]
                mat = np.asarray([c.get("counts") or [] for c in c_list], dtype=np.float64)
                if mat.ndim == 1:
                    mat = mat[None, :]
                obs = pd.DataFrame({"label": labels[: mat.shape[0]]}, index=cell_ids[: mat.shape[0]])
            else:
                mat = np.asarray(raw_obj["counts"], dtype=np.float64)
                if mat.ndim == 1:
                    mat = mat[None, :]
                cell_ids = [str(c) for c in (raw_obj.get("cell_ids") or [f"cell_{i + 1}" for i in range(mat.shape[0])])]
                obs = pd.DataFrame(index=cell_ids[: mat.shape[0]])
                if raw_obj.get("labels"):
                    obs["label"] = [str(x) for x in raw_obj["labels"][: mat.shape[0]]]
            adata = anndata.AnnData(
                X=scipy.sparse.csr_matrix(np.rint(mat).astype(np.int32)),
                obs=obs,
                var=pd.DataFrame(index=genes),
            )
        elif isinstance(raw_obj, dict):
            # Single cell dict: {"ENSG...": count}
            genes = [_clean_gid(k) for k in raw_obj.keys() if ensg_re.match(_clean_gid(k))]
            if not genes:
                raise ValueError("cell_conditioning JSON object must map valid Ensembl IDs (ENSG...) to raw integer UMI counts.")
            vals = np.array([[int(round(float(raw_obj[k])))] for k in raw_obj.keys() if ensg_re.match(_clean_gid(k))], dtype=np.int32).T
            adata = anndata.AnnData(
                X=scipy.sparse.csr_matrix(vals),
                obs=pd.DataFrame(index=["cell_1"]),
                var=pd.DataFrame(index=genes),
            )
        elif isinstance(raw_obj, list) and raw_obj:
            all_genes: List[str] = []
            seen_g = set()
            cell_rows: List[Tuple[str, str, Dict[str, int]]] = []
            for idx, item in enumerate(raw_obj):
                if not isinstance(item, dict):
                    continue
                counts_map = item.get("counts") if isinstance(item.get("counts"), dict) else item
                cid = str(item.get("cell_id") or item.get("id") or f"cell_{idx + 1}")
                lbl = str(item.get("label") or item.get("cell_type") or "cell")
                cleaned_map: Dict[str, int] = {}
                for k, v in counts_map.items():
                    gk = _clean_gid(k)
                    if ensg_re.match(gk):
                        cleaned_map[gk] = int(round(float(v)))
                        if gk not in seen_g:
                            seen_g.add(gk)
                            all_genes.append(gk)
                if cleaned_map:
                    cell_rows.append((cid, lbl, cleaned_map))
            if not cell_rows or not all_genes:
                raise ValueError("cell_conditioning list did not contain any valid Ensembl gene ID counts.")
            g_idx = {g: j for j, g in enumerate(all_genes)}
            mat = np.zeros((len(cell_rows), len(all_genes)), dtype=np.int32)
            for i, (_cid, _lbl, cmap) in enumerate(cell_rows):
                for gk, val in cmap.items():
                    mat[i, g_idx[gk]] = val
            obs = pd.DataFrame(
                {"label": [r[1] for r in cell_rows]},
                index=[r[0] for r in cell_rows],
            )
            adata = anndata.AnnData(
                X=scipy.sparse.csr_matrix(mat),
                obs=obs,
                var=pd.DataFrame(index=all_genes),
            )

    if adata is None:
        return None, {}

    # Clean var_names (strip Ensembl version suffixes & deduplicate) and drop zero-count cells
    clean_names = [_clean_gid(g) for g in adata.var_names]
    valid_gene_mask = [bool(ensg_re.match(g)) for g in clean_names]
    if not any(valid_gene_mask):
        raise ValueError("Single-cell input has no valid Ensembl gene IDs (expected ENSG00000...).")
    adata = adata[:, valid_gene_mask].copy()
    adata.var_names = [_clean_gid(g) for g in adata.var_names]
    # Deduplicate gene IDs if any
    if adata.var_names.duplicated().any():
        adata = adata[:, ~adata.var_names.duplicated()].copy()

    # Validate non-negative integer counts and remove empty cells
    x_csr = adata.X.tocsr() if scipy.sparse.issparse(adata.X) else scipy.sparse.csr_matrix(adata.X)
    if x_csr.nnz == 0:
        raise ValueError("Single-cell input contains no non-zero UMI counts.")
    if np.any(x_csr.data < 0):
        raise ValueError("Single-cell counts must be non-negative raw integer UMI counts.")
    if np.issubdtype(x_csr.data.dtype, np.floating) and not np.all(x_csr.data == np.trunc(x_csr.data)):
        raise ValueError("Single-cell counts must be raw integer UMI counts (not log-normalized or CPM).")
    adata.X = scipy.sparse.csr_matrix((x_csr.data.astype(np.int32), x_csr.indices, x_csr.indptr), shape=x_csr.shape)

    nonzero_cells = np.diff(adata.X.indptr) > 0
    if not np.any(nonzero_cells):
        raise ValueError("Every cell in the single-cell input has 0 non-zero genes.")
    adata = adata[nonzero_cells].copy()

    cells_input = int(adata.shape[0])
    subsampled = False
    if max_cells > 0 and cells_input > max_cells:
        rng = np.random.default_rng(42)
        chosen = np.sort(rng.choice(cells_input, size=max_cells, replace=False))
        adata = adata[chosen].copy()
        subsampled = True

    info = {
        "source": source_desc,
        "cells_input": cells_input,
        "cells_used": int(adata.shape[0]),
        "num_cells": int(adata.shape[0]),
        "num_genes": int(adata.shape[1]),
        "subsampled": subsampled,
    }
    return adata, info


def _summarize_track_data(
    track: Any,
    max_tracks: int = 24,
    profile_bins: int = 256,
    *,
    alt_track: Any = None,
    interval_meta: Optional[Dict[str, Any]] = None,
    variant_pos: Optional[int] = None,
    zoom_bp: int = 4096,
    condition_label: str = "",
) -> Dict[str, Any]:
    """Convert an AlphaGenome TrackData-like object into a rich coordinate-aware JSON summary."""
    # Dispatch specialized AlphaGenome containers cleanly
    if hasattr(track, "junctions") and not isinstance(track, dict):
        return _summarize_junction_data(track, alt_jdata=alt_track, condition_label=condition_label)
    if hasattr(track, "gene_metadata") and not isinstance(track, dict):
        return _summarize_gene_expression_data(track, alt_ged=alt_track, condition_label=condition_label)

    values = getattr(track, "values", None)
    if values is None and isinstance(track, dict):
        return track

    raw_arr, raw_shape = _to_float_ndarray(values)
    if len(raw_shape) == 3 and raw_shape[0] == raw_shape[1]:
        return _summarize_contact_maps(
            track, alt_track=alt_track, interval_meta=interval_meta, condition_label=condition_label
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
        std_val = 0.0
        p95_val = 0.0
        nonzero_frac = 0.0
        if is_np and mat.size > 0:
            col = mat[:, idx]
            mn = float(col.min())
            mx = float(col.max())
            mean = float(col.mean())
            std_val = float(col.std())
            p95_val = float(np.percentile(col, 95))
            nonzero_frac = float(np.mean(np.abs(col) > 1e-6))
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
            "std": round(std_val, 6),
            "p95": round(p95_val, 6),
            "nonzero_fraction": round(nonzero_frac, 4),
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
            peak_diff_idx = int(np.abs(diff_col).argmax())
            info["alt_min"] = round(float(alt_col.min()), 6)
            info["alt_max"] = round(float(alt_col.max()), 6)
            info["alt_mean"] = round(float(alt_col.mean()), 6)
            info["max_abs_diff"] = round(float(abs(diff_col).max()), 6)
            info["max_pos_diff"] = round(float(diff_col.max()), 6)
            info["max_neg_diff"] = round(float(diff_col.min()), 6)
            info["signed_mean_diff"] = round(float(diff_col.mean()), 6)
            info["l2_diff"] = round(float(np.linalg.norm(diff_col)), 6)
            info["peak_diff_position_index"] = peak_diff_idx
            if iv_dict and n_positions > 0:
                iv_start = int(iv_dict["start"])
                iv_width = max(1, int(iv_dict["end"]) - iv_start)
                info["peak_diff_genomic_position"] = int(iv_start + (peak_diff_idx + 0.5) * iv_width / n_positions)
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
            _copy_meta_fields(meta_rows[idx], info, condition_fallback=condition_label)
        elif condition_label:
            info["biosample_curie"] = condition_label
            info["ontology_curie"] = condition_label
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
    condition_label: str = "",
) -> Dict[str, Any]:
    """Summarize all requested modalities on an AlphaGenome ``Output`` (optionally paired with alt)."""
    tracks_by_modality: Dict[str, Any] = {}
    for out_name in requested_outputs:
        if out_name == "CELL_EMBEDDINGS":
            continue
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
            condition_label=condition_label,
        )
    return tracks_by_modality


def _merge_summarized_modalities(per_condition_dicts: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Merge summarized track/contact/junction/gene_expression dicts from multiple v2 conditions."""
    if not per_condition_dicts:
        return {}
    if len(per_condition_dicts) == 1:
        return per_condition_dicts[0]

    merged: Dict[str, Any] = {}
    for mod_map in per_condition_dicts:
        for mod, mdata in (mod_map or {}).items():
            if not isinstance(mdata, dict):
                continue
            if mod not in merged:
                merged[mod] = {
                    k: (list(v) if isinstance(v, list) else v)
                    for k, v in mdata.items()
                }
                continue
            dst = merged[mod]
            kind = dst.get("kind", "tracks")
            if kind in ("tracks", "contact_maps"):
                existing = list(dst.get("tracks") or [])
                offset = len(existing)
                for tr in mdata.get("tracks") or []:
                    tc = dict(tr)
                    tc["track_index"] = offset + len(existing) - offset
                    existing.append(tc)
                dst["tracks"] = existing[:48]
                dst["num_tracks"] = int(dst.get("num_tracks") or 0) + int(mdata.get("num_tracks") or 0)
                dst["tracks_returned"] = len(dst["tracks"])
            elif kind == "junctions":
                combined = list(dst.get("junctions") or []) + list(mdata.get("junctions") or [])
                combined.sort(key=lambda r: abs(r.get("delta") if r.get("delta") is not None else (r.get("score") or 0.0)), reverse=True)
                dst["junctions"] = combined[:120]
                dst["num_junctions"] = int(dst.get("num_junctions") or 0) + int(mdata.get("num_junctions") or 0)
                dst["junctions_returned"] = len(dst["junctions"])
            elif kind == "gene_expression":
                combined_g = list(dst.get("genes") or []) + list(mdata.get("genes") or [])
                combined_g.sort(key=lambda r: abs(r.get("log2fc")) if r.get("log2fc") is not None else (r.get("cpm") or 0.0), reverse=True)
                dst["genes"] = combined_g[:200]
                dst["tracks"] = (list(dst.get("tracks") or []) + list(mdata.get("tracks") or []))[:32]
                dst["num_tracks"] = int(dst.get("num_tracks") or 0) + int(mdata.get("num_tracks") or 0)
                dst["genes_returned"] = len(dst["genes"])
    return merged


def _merge_variant_deltas(per_condition_deltas: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Combine per-modality variant delta metrics across multiple v2 conditions (max over conditions)."""
    if not per_condition_deltas:
        return {}
    if len(per_condition_deltas) == 1:
        return per_condition_deltas[0]
    merged: Dict[str, Any] = {}
    for dmap in per_condition_deltas:
        for mod, stats in (dmap or {}).items():
            if not isinstance(stats, dict):
                continue
            cur = merged.get(mod)
            if cur is None or (stats.get("max_abs_diff") or 0.0) > (cur.get("max_abs_diff") or 0.0):
                merged[mod] = dict(stats)
    return merged


def _summarize_imputation_counts(output: Dict[str, Any]) -> Dict[str, int]:
    """Count tracks/scores by AlphaGenome 2 ``imputation_mode`` provenance."""
    counts: Dict[str, int] = {"observed": 0, "imputed_supported": 0, "imputed_exploratory": 0}
    track_groups = output.get("reference_tracks") or output.get("tracks") or {}
    if isinstance(track_groups, dict):
        for mdata in track_groups.values():
            if not isinstance(mdata, dict):
                continue
            for item in (mdata.get("tracks") or []) + (mdata.get("junctions") or []):
                if isinstance(item, dict):
                    mode = str(item.get("imputation_mode") or "").strip().lower()
                    if mode in counts:
                        counts[mode] += 1
    if sum(counts.values()) == 0:
        vs = output.get("variant_scores") or output.get("interval_scores") or {}
        for row in (vs.get("rows") or []) if isinstance(vs, dict) else []:
            if isinstance(row, dict):
                mode = str(row.get("imputation_mode") or "").strip().lower()
                if mode in counts:
                    counts[mode] += 1
    return counts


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
    cell_conditioning: bool = False,
    include_active: bool = False,
) -> List[Any]:
    """Build list of AlphaGenome 2 / v1 variant scorer objects respecting organism,
    expression-conditioning eligibility, and v2's 23-scorer request cap.
    """
    rec_map = getattr(variant_scorers_mod, "RECOMMENDED_VARIANT_SCORERS", {}) or {}
    cc_only_types = getattr(variant_scorers_mod, "CELL_CONDITIONING_ONLY_OUTPUT_TYPES", frozenset()) or frozenset()

    def _is_allowed(scorer: Any) -> bool:
        if not cell_conditioning and cc_only_types:
            req_out = getattr(scorer, "requested_output", None)
            if req_out in cc_only_types:
                return False
        return True

    def _get_recommended() -> List[Any]:
        if hasattr(variant_scorers_mod, "get_recommended_scorers"):
            try:
                return list(
                    variant_scorers_mod.get_recommended_scorers(org_enum, cell_conditioning=cell_conditioning)
                )[:MAX_VARIANT_SCORERS_V2]
            except TypeError:
                try:
                    return [s for s in variant_scorers_mod.get_recommended_scorers(org_enum) if _is_allowed(s)][:MAX_VARIANT_SCORERS_V2]
                except Exception:  # noqa: BLE001
                    pass
            except Exception:  # noqa: BLE001
                pass
        return [s for s in rec_map.values() if _is_allowed(s)][:MAX_VARIANT_SCORERS_V2]

    if requested_scorers in (None, "", "recommended", "all"):
        if requested_scorers in ("recommended", "all"):
            return _get_recommended()
        if requested_outputs:
            matched: List[Any] = []
            seen_s = set()
            for k in requested_outputs:
                if k in rec_map and _is_allowed(rec_map[k]) and k not in seen_s:
                    matched.append(rec_map[k])
                    seen_s.add(k)
                if include_active:
                    ak = f"{k}_ACTIVE"
                    if ak in rec_map and _is_allowed(rec_map[ak]) and ak not in seen_s:
                        matched.append(rec_map[ak])
                        seen_s.add(ak)
            if matched:
                return matched[:MAX_VARIANT_SCORERS_V2]
        return _get_recommended()

    if isinstance(requested_scorers, str):
        keys = [k.strip().upper().replace("-", "_") for k in re.split(r"[,;\s]+", requested_scorers) if k.strip()]
    elif isinstance(requested_scorers, (list, tuple, set)):
        keys = [str(k).strip().upper().replace("-", "_") for k in requested_scorers if str(k).strip()]
    else:
        keys = []

    if "RECOMMENDED" in keys or "ALL" in keys:
        return _get_recommended()

    selected: List[Any] = []
    seen_keys = set()
    unknown: List[str] = []
    for k in keys:
        if k in seen_keys:
            continue
        if k in rec_map:
            if _is_allowed(rec_map[k]):
                selected.append(rec_map[k])
                seen_keys.add(k)
        else:
            unknown.append(k)
    if unknown and not selected:
        raise ValueError(
            f"Unknown variant scorer(s): {', '.join(unknown)}. Available: {', '.join(sorted(rec_map.keys()))}."
        )
    return (selected or _get_recommended())[:MAX_VARIANT_SCORERS_V2]


def _resolve_interval_scorers(
    interval_scorers_mod: Any,
    dna_client_mod: Any,
    requested: Any = None,
    *,
    width: Any = None,
    aggregation: str = "MEAN",
    interval_width: int = 131072,
    cell_conditioning: bool = False,
) -> List[Any]:
    """Build customizable AlphaGenome 2 ``GeneMaskScorer`` interval scorers."""
    if interval_scorers_mod is None:
        return []
    rec_map = getattr(interval_scorers_mod, "RECOMMENDED_INTERVAL_SCORERS", {}) or {}
    gene_mask_cls = getattr(interval_scorers_mod, "GeneMaskScorer", None)
    agg_enum_cls = getattr(interval_scorers_mod, "IntervalAggregationType", None)

    # Pick largest supported width <= interval_width
    raw_w = None
    if width not in (None, ""):
        try:
            raw_w = int(str(width).strip())
        except (TypeError, ValueError):
            raw_w = None
    valid_widths = [w for w in SUPPORTED_INTERVAL_SCORER_WIDTHS if w <= interval_width]
    if not valid_widths:
        valid_widths = [501]
    eff_width = raw_w if (raw_w in valid_widths) else valid_widths[-1]

    agg_key = str(aggregation or "MEAN").strip().upper()
    if agg_key not in SUPPORTED_INTERVAL_AGGREGATIONS:
        agg_key = "MEAN"
    agg_val = getattr(agg_enum_cls, agg_key, None) if agg_enum_cls is not None else None

    if requested in (None, "", "recommended"):
        if gene_mask_cls is not None and agg_val is not None and hasattr(dna_client_mod, "OutputType"):
            return [gene_mask_cls(requested_output=dna_client_mod.OutputType.RNA_SEQ, width=eff_width, aggregation_type=agg_val)]
        return list(rec_map.values())

    if isinstance(requested, str):
        keys = [k.strip().upper().replace("-", "_") for k in re.split(r"[,;\s]+", requested) if k.strip()]
    elif isinstance(requested, (list, tuple, set)):
        keys = [str(k).strip().upper().replace("-", "_") for k in requested if str(k).strip()]
    else:
        keys = []

    scorers: List[Any] = []
    seen = set()
    for k in keys:
        if k in seen or k not in SUPPORTED_INTERVAL_SCORER_OUTPUTS:
            continue
        if k == "SC_GENE_EXPRESSION_DENOISED" and not cell_conditioning:
            continue
        if gene_mask_cls is not None and agg_val is not None and hasattr(dna_client_mod, "OutputType") and hasattr(dna_client_mod.OutputType, k):
            try:
                scorers.append(
                    gene_mask_cls(
                        requested_output=getattr(dna_client_mod.OutputType, k),
                        width=eff_width,
                        aggregation_type=agg_val,
                    )
                )
                seen.add(k)
            except Exception:  # noqa: BLE001
                continue
    return scorers[:MAX_VARIANT_SCORERS_V2] or list(rec_map.values())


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
    max_rows: int = 800,
) -> Dict[str, Any]:
    """Flatten AlphaGenome AnnData variant/interval score outputs via ``tidy_scores()``.

    Handles both AlphaGenome 2 (``raw_score``, ``biosample_curie``, ``imputation_mode``,
    ``cpg_position`` for MethylationScorer) and legacy v1 (``quantile_score``, ``ontology_curie``).
    """
    # Avoid O(n_obs) row-by-row AnnData iteration when tidy_scores receives a 1D list[AnnData]
    norm_scores = scores_obj
    try:
        import anndata  # type: ignore

        if isinstance(scores_obj, (list, tuple)) and scores_obj and isinstance(scores_obj[0], anndata.AnnData):
            norm_scores = [scores_obj]
    except Exception:  # noqa: BLE001
        pass

    df = None
    if variant_scorers_mod is not None and hasattr(variant_scorers_mod, "tidy_scores"):
        for call_kw in (
            {"match_gene_strand": True, "stringify_objects": True},
            {"match_gene_strand": True},
            {},
        ):
            try:
                df = variant_scorers_mod.tidy_scores(norm_scores, **call_kw)
                break
            except TypeError:
                continue
            except Exception as exc:  # noqa: BLE001
                logger.debug("tidy_scores attempt (%s) failed: %s", call_kw, exc)
                continue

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
                    # Synchronize biosample_curie and ontology_curie across v1/v2
                    curie = clean.get("biosample_curie") or clean.get("ontology_curie")
                    if curie:
                        clean["biosample_curie"] = curie
                        clean["ontology_curie"] = curie
                    # Normalize integer CpG coordinates (pandas upcasts int+NaN columns to float)
                    if clean.get("cpg_position") is not None:
                        try:
                            clean["cpg_position"] = int(round(float(clean["cpg_position"])))
                        except (TypeError, ValueError):
                            pass
                    # Friendly target label (gene_name, gene_id, or CpG site for MethylationScorer)
                    if not clean.get("gene_name") and clean.get("cpg_position") is not None:
                        clean["target_label"] = f"CpG:{clean['cpg_position']}"
                    else:
                        clean["target_label"] = str(clean.get("gene_name") or clean.get("gene_id") or "")
                    rows.append(clean)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Could not convert tidy_scores DataFrame: %s", exc)

    has_quantiles = any(r.get("quantile_score") is not None for r in rows)

    def _sort_key(r: Dict[str, Any]) -> Tuple[float, float]:
        q = abs(_safe_float(r.get("quantile_score")) or 0.0)
        raw = abs(_safe_float(r.get("raw_score")) or 0.0)
        return (q, raw) if has_quantiles else (raw, q)

    rows.sort(key=_sort_key, reverse=True)

    by_modality: Dict[str, Dict[str, Any]] = {}
    by_gene: Dict[str, Dict[str, Any]] = {}
    by_imputation: Dict[str, int] = {"observed": 0, "imputed_supported": 0, "imputed_exploratory": 0}

    for r in rows:
        mod = str(r.get("output_type") or r.get("variant_scorer") or "OTHER")
        q = _safe_float(r.get("quantile_score"))
        raw = _safe_float(r.get("raw_score")) or 0.0
        imp = str(r.get("imputation_mode") or "").strip().lower()
        if imp in by_imputation:
            by_imputation[imp] += 1

        cur = by_modality.get(mod)
        if cur is None:
            by_modality[mod] = {
                "count": 1,
                "top_quantile": q,
                "top_raw": raw,
                "max_abs_raw": abs(raw),
                "positive_count": 1 if raw > 0 else 0,
                "negative_count": 1 if raw < 0 else 0,
                "top_track": r.get("track_name") or r.get("biosample_name") or "",
                "top_gene": r.get("target_label") or r.get("gene_name") or "",
                "top_biosample": r.get("biosample_name") or "",
            }
        else:
            cur["count"] += 1
            if abs(raw) > cur["max_abs_raw"]:
                cur["max_abs_raw"] = abs(raw)
            if raw > 0:
                cur["positive_count"] += 1
            elif raw < 0:
                cur["negative_count"] += 1

        gkey = str(r.get("gene_name") or r.get("gene_id") or "").strip()
        if gkey:
            gcur = by_gene.get(gkey)
            if gcur is None:
                by_gene[gkey] = {
                    "gene_name": gkey,
                    "gene_id": str(r.get("gene_id") or ""),
                    "gene_type": str(r.get("gene_type") or ""),
                    "count": 1,
                    "top_raw": raw,
                    "top_quantile": q,
                    "top_modality": mod,
                    "top_biosample": str(r.get("biosample_name") or ""),
                }
            else:
                gcur["count"] += 1

    top_genes = sorted(
        by_gene.values(),
        key=lambda g: abs(_safe_float(g.get("top_quantile")) or 0.0) if has_quantiles else abs(_safe_float(g.get("top_raw")) or 0.0),
        reverse=True,
    )[:25]

    return {
        "total_scores": len(rows),
        "scores_returned": min(len(rows), max_rows),
        "has_quantiles": has_quantiles,
        "by_modality": by_modality,
        "by_imputation_mode": by_imputation,
        "top_genes": top_genes,
        "rows": rows[:max_rows],
    }


def _summarize_ism_output(
    ism_scores: Any,
    ism_interval_meta: Dict[str, Any],
    ism_mod: Any,
    *,
    scorer_name: str,
) -> Dict[str, Any]:
    """Extract 4xL ISM contribution matrix + signed ref-base logo + top single-nucleotide substitutions."""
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
    logo_scores: List[float] = []
    position_importance: List[float] = []
    ref_bases: List[str] = []
    start = int(ism_interval_meta["start"])
    end = int(ism_interval_meta["end"])
    width = max(0, end - start)

    ref_by_pos: Dict[int, str] = {}
    score_by_pos_base: Dict[Tuple[int, str], float] = {}
    for m in top_mutations:
        p = m["position"]
        if m["reference_bases"]:
            ref_by_pos[p] = m["reference_bases"][0]
        if m["alternate_bases"]:
            score_by_pos_base[(p, m["alternate_bases"][0])] = m["score"]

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

    base_idx_map = {"A": 0, "C": 1, "G": 2, "T": 3}
    for offset in range(len(matrix_rows)):
        gpos = start + offset + 1
        ref_b = ref_by_pos.get(gpos, "N")
        ref_bases.append(ref_b)
        row = matrix_rows[offset]
        position_importance.append(round(sum(abs(v) for v in row), 5))
        # Signed reference-base contribution: negative mean of alt mutations (losing ref base hurts activity -> positive ref contribution)
        alt_vals = [row[bi] for b, bi in base_idx_map.items() if b != ref_b]
        logo_scores.append(round(-sum(alt_vals) / max(1, len(alt_vals)), 5))

    top_mutations.sort(key=lambda m: abs(m["score"]), reverse=True)
    return {
        "kind": "ism",
        "scorer": scorer_name,
        "ism_interval": ism_interval_meta,
        "vocabulary": ["A", "C", "G", "T"],
        "reference_sequence": "".join(ref_bases),
        "matrix": matrix_rows,
        "logo_scores": logo_scores,
        "position_importance": position_importance,
        "num_variants_scored": len(top_mutations),
        "top_mutations": top_mutations[:60],
    }


def _summarize_gradients_output(
    grad_out: Any,
    *,
    profile_bins: int = 256,
    condition_label: str = "",
) -> Dict[str, Any]:
    """Summarize AlphaGenome 2 ``InputGradientsOutput`` for enhancer-to-gene attribution.

    Computes signed and absolute saliency profiles, ±10 kb TSS-local zoom, and
    Gaussian-smoothed 500 bp candidate enhancer calls (aligned with
    ``alphagenome.interpretation.enhancer_scoring``).
    """
    grads = getattr(grad_out, "gradients", None)
    iv = getattr(grad_out, "interval", None)
    target_gene = getattr(grad_out, "target_gene", None)
    scalar_score = _safe_float(getattr(grad_out, "scalar_score", None))
    output_type = getattr(grad_out, "output_type", None)
    out_type_name = getattr(output_type, "name", str(output_type or "RNA_SEQ"))
    track_meta_rows = _extract_meta_rows(getattr(grad_out, "track_metadata", None))

    iv_dict = (
        {"chromosome": str(iv.chromosome), "start": int(iv.start), "end": int(iv.end), "strand": str(getattr(iv, "strand", "."))}
        if iv is not None and hasattr(iv, "chromosome") else None
    )
    arr, shape = _to_float_ndarray(grads)
    saliency_1d: List[float] = []
    signed_1d: List[float] = []
    tss_zoom_iv: Optional[Dict[str, Any]] = None
    tss_zoom_abs: List[float] = []
    tss_zoom_signed: List[float] = []
    top_peaks: List[Dict[str, Any]] = []

    # Calibrated AlphaGenome 2 enhancer score thresholds (1 Mb window)
    cal_thresholds = {"RNA_SEQ": 0.0017, "SC_GENE_EXPRESSION": 0.0012}
    cal_threshold = cal_thresholds.get(out_type_name)

    try:
        import numpy as np  # type: ignore

        if isinstance(arr, np.ndarray) and arr.size > 0:
            # In AlphaGenome 2, gradients are mean-centered grad * one_hot_input (shape [L, 4]);
            # summing over base axis preserves sign (activating + vs repressive -).
            signed_bp = arr.sum(axis=-1, dtype=np.float64) if arr.ndim >= 2 else arr.astype(np.float64)
            abs_bp = np.abs(signed_bp)
            saliency_1d = _downsample_1d(abs_bp, profile_bins)
            signed_1d = _downsample_1d(signed_bp, profile_bins)

            if iv_dict and len(abs_bp) > 0:
                iv_start = iv_dict["start"]
                iv_end = iv_dict["end"]
                iv_width = max(1, iv_end - iv_start)
                tss = (iv_start + iv_end) // 2
                n_pos = len(abs_bp)

                # ±10 kb local zoom around median TSS
                zoom_half = min(10_000, iv_width // 2)
                zs = max(iv_start, tss - zoom_half)
                ze = min(iv_end, tss + zoom_half)
                if ze > zs:
                    i0 = max(0, min(n_pos - 1, int((zs - iv_start) * n_pos / iv_width)))
                    i1 = max(i0 + 1, min(n_pos, int((ze - iv_start) * n_pos / iv_width)))
                    tss_zoom_iv = {"chromosome": iv_dict["chromosome"], "start": zs, "end": ze}
                    tss_zoom_abs = _downsample_1d(abs_bp[i0:i1], min(160, i1 - i0))
                    tss_zoom_signed = _downsample_1d(signed_bp[i0:i1], min(160, i1 - i0))

                # Candidate enhancer scoring via official enhancer_scoring when interval matches full bp length
                scored_tiles_used = False
                if n_pos == iv_width and n_pos >= 1000:
                    try:
                        from alphagenome.interpretation import enhancer_scoring  # type: ignore

                        tiles = enhancer_scoring.tile_interval(iv, tile_size=500, step_size=250)
                        if tiles:
                            edf = enhancer_scoring.score_enhancers(grad_out, tiles)
                            if edf is not None and not edf.empty:
                                edf = edf.dropna(subset=["gradient_score"]).sort_values("gradient_score", ascending=False)
                                # Greedy non-overlapping top 25 candidate enhancer summits (>= 1 kb apart)
                                picked: List[Dict[str, Any]] = []
                                for row in edf.itertuples(index=False):
                                    mid = (int(row.start) + int(row.end)) // 2
                                    if any(abs(mid - p["position"]) < 1000 for p in picked):
                                        continue
                                    w0 = max(0, int(row.start) - iv_start)
                                    w1 = min(n_pos, int(row.end) - iv_start)
                                    mean_signed = float(signed_bp[w0:w1].mean()) if w1 > w0 else 0.0
                                    gscore = float(row.gradient_score)
                                    picked.append({
                                        "chromosome": str(row.chromosome),
                                        "start": int(row.start),
                                        "end": int(row.end),
                                        "position": mid,
                                        "distance_to_tss_bp": mid - tss,
                                        "saliency": round(gscore, 6),
                                        "gradient_score": round(gscore, 6),
                                        "signed_score": round(mean_signed, 6),
                                        "direction": "activating" if mean_signed >= 0 else "repressive",
                                        "passes_threshold": bool(cal_threshold is not None and gscore >= cal_threshold),
                                    })
                                    if len(picked) >= 25:
                                        break
                                top_peaks = picked
                                scored_tiles_used = bool(top_peaks)
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("Official enhancer_scoring skipped (falling back to binned peaks): %s", exc)

                if not scored_tiles_used and saliency_1d:
                    n_bins = len(saliency_1d)
                    bin_bp = max(1, iv_width // n_bins)
                    ranked = sorted(enumerate(saliency_1d), key=lambda x: x[1], reverse=True)[:20]
                    for b_idx, val in ranked:
                        pos = int(iv_start + (b_idx + 0.5) * iv_width / n_bins)
                        s_val = signed_1d[b_idx] if b_idx < len(signed_1d) else val
                        top_peaks.append({
                            "chromosome": iv_dict["chromosome"],
                            "start": max(iv_start, pos - bin_bp // 2),
                            "end": min(iv_end, pos + bin_bp // 2),
                            "bin_index": b_idx,
                            "position": pos,
                            "distance_to_tss_bp": pos - tss,
                            "saliency": round(float(val), 6),
                            "gradient_score": round(float(val), 6),
                            "signed_score": round(float(s_val), 6),
                            "direction": "activating" if s_val >= 0 else "repressive",
                            "passes_threshold": bool(cal_threshold is not None and float(val) >= cal_threshold),
                        })
    except Exception:  # noqa: BLE001
        pass

    gene_info: Dict[str, Any] = {}
    if isinstance(target_gene, dict):
        gene_info = {str(k): str(v) for k, v in target_gene.items() if v is not None}
    elif target_gene is not None:
        for attr in ("gene_id", "gene_name", "name", "gene_type", "chromosome", "start", "end", "strand"):
            val = getattr(target_gene, attr, None)
            if val is not None:
                gene_info[attr] = str(val)
        tg_iv = getattr(target_gene, "interval", None)
        if tg_iv is not None and hasattr(tg_iv, "chromosome"):
            gene_info.setdefault("chromosome", str(tg_iv.chromosome))
            gene_info.setdefault("start", int(tg_iv.start))
            gene_info.setdefault("end", int(tg_iv.end))
            gene_info.setdefault("strand", str(getattr(tg_iv, "strand", ".")))
        if not gene_info:
            gene_info["label"] = str(target_gene)

    biosample_name = ""
    imputation_mode = ""
    if track_meta_rows:
        biosample_name = str(track_meta_rows[0].get("biosample_name") or "")
        imputation_mode = str(track_meta_rows[0].get("imputation_mode") or "")

    return {
        "kind": "gradients",
        "output_type": out_type_name,
        "scalar_score": round(scalar_score, 6) if scalar_score is not None else None,
        "target_gene": gene_info,
        "biosample_name": biosample_name,
        "imputation_mode": imputation_mode,
        "condition": condition_label,
        "tracks_aggregated": len(track_meta_rows),
        "interval": iv_dict,
        "tss_position": ((iv_dict["start"] + iv_dict["end"]) // 2) if iv_dict else None,
        "calibrated_threshold": cal_threshold,
        "shape": list(shape),
        "profile_bins": len(saliency_1d),
        "binned_saliency": saliency_1d,
        "binned_signed_saliency": signed_1d,
        "tss_zoom_interval": tss_zoom_iv,
        "tss_zoom_saliency": tss_zoom_abs,
        "tss_zoom_signed_saliency": tss_zoom_signed,
        "enhancers_above_threshold": sum(1 for p in top_peaks if p.get("passes_threshold")),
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
    api_version: str = DEFAULT_API_VERSION,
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
    include_active_scorers: Any = False,
    run_interval_scorers: Any = False,
    interval_scorers: Any = None,
    interval_scorer_width: Any = None,
    interval_scorer_agg: str = "MEAN",
    ism_interval: str = "",
    ism_width: Any = 32,
    ism_scorer: str = "DNASE",
    gene_id: str = "",
    gradient_output: str = "RNA_SEQ",
    zoom_bp: Any = 4096,
    cell_conditioning_path: str = "",
    cell_conditioning_json: Any = None,
    cell_condition_name: str = "",
    endpoint_url: Optional[str] = None,
    api_key: Optional[str] = None,
) -> Dict[str, Any]:
    """Run AlphaGenome 2 (v2 default) via Google DeepMind hosted API, explicit v1 fallback, or self-hosted container."""
    mode = str(prediction_mode or "sequence").strip().lower()
    if mode not in SUPPORTED_MODES:
        raise ValueError(f"Unsupported prediction_mode '{prediction_mode}'. Must be one of: {', '.join(SUPPORTED_MODES)}.")

    org = normalize_organism(organism)
    strand_filter = normalize_strand(strand)
    obs_only = _to_bool(observed_only, default=False)
    inc_active = _to_bool(include_active_scorers, default=False)
    cond_str = str(condition or "").strip()
    ontologies = normalize_ontology_terms(ontology_terms)
    has_cc_input = bool(str(cell_conditioning_path or "").strip() or cell_conditioning_json not in (None, ""))

    # Resolve API version (AlphaGenome 2 / v2 is default unless v1 explicitly requested)
    raw_outputs_all = normalize_requested_outputs(requested_outputs, api_version="v1") if str(api_version or "").strip().lower() in ("v1", "1") else None
    resolved_api_ver = normalize_api_version(
        api_version,
        mode=mode,
        outputs=raw_outputs_all or (
            [str(x).strip().upper() for x in (requested_outputs if isinstance(requested_outputs, (list, tuple, set)) else re.split(r"[,;\s]+", str(requested_outputs or ""))) if str(x).strip()]
            if requested_outputs not in (None, "") else ()
        ),
        condition=cond_str,
        observed_only=obs_only,
        has_cell_conditioning=has_cc_input,
    )
    resolved_model_ver = normalize_model_version(model_version) if resolved_api_ver == "v2" else ""

    warnings_list: List[str] = []
    if resolved_api_ver == "v2" and requested_outputs not in (None, ""):
        raw_items = (
            [str(x).strip().upper().replace("-", "_") for x in requested_outputs if str(x).strip()]
            if isinstance(requested_outputs, (list, tuple, set))
            else [p.strip().upper().replace("-", "_") for p in re.split(r"[,;\s]+", str(requested_outputs)) if p.strip()]
        )
        if "PROCAP" in raw_items and len(set(raw_items)) > 1:
            warnings_list.append(
                "PROCAP is v1-only and was omitted on AlphaGenome 2 (use CAGE on v2, or set api_version='v1')."
            )

    outputs = normalize_requested_outputs(requested_outputs, api_version=resolved_api_ver)
    # Derived outputs (Polyadenylation) are scored from the RNA-seq track, so the model is asked
    # for the predicted tracks only; the derived output stays in ``outputs`` to pick its scorer.
    derived_outputs = [o for o in outputs if o in DERIVED_OUTPUT_TYPES]
    track_outputs = [o for o in outputs if o not in DERIVED_OUTPUT_TYPES]
    if derived_outputs and "RNA_SEQ" not in track_outputs:
        track_outputs.append("RNA_SEQ")
    track_outputs = track_outputs or ["RNA_SEQ", "DNASE"]

    # Expression-conditioning-only outputs (SC_GENE_EXPRESSION_DENOISED, CELL_EMBEDDINGS)
    if resolved_api_ver == "v2" and not has_cc_input and mode != "encode_cells":
        cc_requested = [o for o in track_outputs if o in CELL_CONDITIONING_ONLY_OUTPUT_TYPES]
        if cc_requested:
            remaining = [o for o in track_outputs if o not in CELL_CONDITIONING_ONLY_OUTPUT_TYPES]
            if not remaining:
                raise ValueError(
                    f"Output modality {', '.join(cc_requested)} requires AlphaGenome 2 single-cell expression "
                    "conditioning (`cell_conditioning_path` or `cell_conditioning_json` + `cell_condition_name`)."
                )
            warnings_list.append(
                f"Skipped {', '.join(cc_requested)} (requires single-cell expression conditioning input)."
            )
            track_outputs = remaining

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
    gene_ids: List[str] = parse_gene_ids_input(gene_id)
    clean_gene_id = gene_ids[0] if gene_ids else ""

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
        if not gene_ids:
            raise ValueError("gene_id (Ensembl gene ID, e.g. 'ENSG00000188157') is required for gradients mode.")
        if effective_len not in (131072, 1048576):
            effective_len = 1048576 if effective_len >= 524288 else 131072
    elif mode == "encode_cells":
        if not has_cc_input:
            raise ValueError(
                "Single-cell raw UMI counts (cell_conditioning_path or cell_conditioning_json) are required for encode_cells mode."
            )
        if org != "HOMO_SAPIENS":
            raise ValueError("AlphaGenome 2 single-cell encoding (encode_cells) is only supported for Homo sapiens.")

    # Load optional single-cell expression conditioning AnnData
    cc_adata = None
    cc_info: Dict[str, Any] = {}
    cc_name = str(cell_condition_name or "").strip()
    if has_cc_input:
        if org != "HOMO_SAPIENS":
            raise ValueError("AlphaGenome 2 expression conditioning is only supported for Homo sapiens.")
        cc_adata, cc_info = _load_cell_conditioning_anndata(
            cell_conditioning_path=cell_conditioning_path,
            cell_conditioning_json=cell_conditioning_json,
            max_cells=MAX_ENCODE_CELLS if mode == "encode_cells" else MAX_CONDITIONING_CELLS,
        )
        if not cc_name:
            cc_name = os.path.splitext(cc_info.get("source") or "custom_cells")[0] or "custom_cells"

    # --- Self-hosted Model Library / custom HTTP container ---
    if not is_google_alphagenome_url(target_url):
        if mode in ("score_variant", "ism", "gradients", "encode_cells"):
            raise ValueError(
                f"Mode '{mode}' currently runs on the hosted Google DeepMind AlphaGenome 2 API "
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

    # --- Hosted Google DeepMind AlphaGenome API (AlphaGenome 2 / v2 default, or explicit v1) ---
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
    if resolved_model_ver and hasattr(dna_client, "ModelVersion"):
        if hasattr(dna_client.ModelVersion, resolved_model_ver):
            create_kwargs["model_version"] = getattr(dna_client.ModelVersion, resolved_model_ver)

    try:
        client = dna_client.create(**create_kwargs)
    except TypeError:
        # Backwards compatibility with minimal test mocks of dna_client.create(api_key, address=...)
        create_kwargs.pop("model_version", None)
        client = dna_client.create(**create_kwargs)

    org_enum = getattr(dna_client.Organism, org)
    out_enums = [getattr(dna_client.OutputType, o) for o in track_outputs if hasattr(dna_client.OutputType, o)]

    # Resolve AlphaGenome 2 reference conditions (mandatory unless cell_conditioning or encode_cells)
    v2_conditions: List[str] = []
    used_default_cond = False
    if resolved_api_ver == "v2" and cc_adata is None and mode != "encode_cells":
        v2_conditions, used_default_cond = normalize_v2_conditions(
            cond_str, ontologies, organism=org, allow_default=True
        )
    v2_condition: Optional[str] = v2_conditions[0] if v2_conditions else None

    def _cond_kwargs(cond_val: Optional[str] = None) -> Dict[str, Any]:
        if cc_adata is not None:
            return {"cell_conditioning": cc_adata, "cell_condition_name": cc_name}
        return {"condition": cond_val or v2_condition}

    t0 = time.monotonic()
    result: Dict[str, Any] = {
        "status": "success",
        "model": "alphagenome",
        "model_family": "AlphaGenome 2" if resolved_api_ver == "v2" else "AlphaGenome 1",
        "backend": "google_deepmind_api",
        "api_version": resolved_api_ver,
        "model_version": resolved_model_ver or ("ALL_FOLDS" if resolved_api_ver == "v2" else ""),
        "mode": mode,
        "organism": org,
        "sequence_length": effective_len if mode != "encode_cells" else None,
        "strand_filter": strand_filter,
        "observed_only": obs_only,
        "requested_outputs": outputs if mode != "encode_cells" else ["CELL_EMBEDDINGS"],
        "ontology_terms": ontologies or [],
        "condition": v2_condition or (f"expr:{cc_name}" if cc_adata is not None else ""),
        "conditions": v2_conditions,
        "default_condition_applied": used_default_cond,
        "links": ALPHAGENOME_LINKS,
    }
    if cc_info:
        result["cell_conditioning"] = {**cc_info, "condition_name": cc_name}

    if mode == "encode_cells":
        if not hasattr(client, "encode_cells"):
            raise RuntimeError("encode_cells requires AlphaGenome 2 (alphagenome.models.v2.dna_client).")
        try:
            raw_emb = client.encode_cells(cc_adata, progress_bar=False)
        except TypeError:
            raw_emb = client.encode_cells(cc_adata)
        result["cell_embeddings"] = _summarize_cell_embeddings(raw_emb, adata=cc_adata, condition_name=cc_name)

    elif mode == "sequence":
        iv_obj = (
            genome.Interval(
                chromosome=interval_meta["chromosome"],
                start=interval_meta["start"],
                end=interval_meta["end"],
                strand=interval_meta.get("strand", "."),
            )
            if interval_meta is not None else None
        )

        def _predict_seq_one(seq_value: str, cond_val: Optional[str]) -> Any:
            if resolved_api_ver == "v2":
                kw: Dict[str, Any] = {
                    "sequence": seq_value,
                    "organism": org_enum,
                    "requested_outputs": out_enums,
                    **_cond_kwargs(cond_val),
                }
                if iv_obj is not None:
                    kw["interval"] = iv_obj
                try:
                    out_obj = client.predict_sequence(**kw)
                except TypeError:
                    kw.pop("interval", None)
                    out_obj = client.predict_sequence(**kw)
            else:
                out_obj = client.predict_sequence(
                    sequence=seq_value,
                    organism=org_enum,
                    requested_outputs=out_enums,
                    ontology_terms=ontologies,
                )
            return _apply_output_filters(out_obj, strand=strand_filter, observed_only=obs_only)

        cond_iter = v2_conditions if (resolved_api_ver == "v2" and cc_adata is None) else [None]
        ref_outs = [_predict_seq_one(padded_seq, c) for c in cond_iter]
        result["input_sequence_length"] = raw_seq_len
        if interval_meta:
            result["interval"] = interval_meta

        # Extract optional CELL_EMBEDDINGS returned alongside cell_conditioning
        if "CELL_EMBEDDINGS" in track_outputs and ref_outs:
            ce_val = getattr(ref_outs[0], "cell_embeddings", None)
            if ce_val is not None:
                result["cell_embeddings"] = _summarize_cell_embeddings(ce_val, adata=cc_adata, condition_name=cc_name)

        if padded_alt_seq:
            alt_outs = [_predict_seq_one(padded_alt_seq, c) for c in cond_iter]
            result["alt_sequence_length"] = alt_seq_len
            comp = summarize_sequence_pair_difference(sequence, alt_sequence_clean)
            result["sequence_comparison"] = comp
            # Provide virtual sequence coordinates for zoom around mutation if no genomic interval given
            seq_iv = interval_meta or {"chromosome": "custom_dna", "start": 0, "end": effective_len, "strand": "+"}
            mut_pos = None
            offset = (effective_len - raw_seq_len) // 2
            if comp.get("substitutions"):
                mut_pos = offset + int(comp["substitutions"][0]["position"])
            elif comp.get("shared_prefix_bp") is not None:
                mut_pos = offset + int(comp["shared_prefix_bp"])
            ref_summaries = [
                _summarize_prediction_output(
                    ro, track_outputs, alt_output_obj=ao, interval_meta=seq_iv,
                    variant_pos=mut_pos, zoom_bp=min(zoom_window_bp, max(512, raw_seq_len * 2)),
                    condition_label=c or cc_name,
                )
                for ro, ao, c in zip(ref_outs, alt_outs, cond_iter)
            ]
            alt_summaries = [
                _summarize_prediction_output(ao, track_outputs, interval_meta=seq_iv, condition_label=c or cc_name)
                for ao, c in zip(alt_outs, cond_iter)
            ]
            delta_list = [_summarize_variant_deltas(ro, ao, track_outputs) for ro, ao in zip(ref_outs, alt_outs)]
            result["reference_tracks"] = _merge_summarized_modalities(ref_summaries)
            result["alternate_tracks"] = _merge_summarized_modalities(alt_summaries)
            result["variant_effects"] = _merge_variant_deltas(delta_list)
        else:
            summaries = [
                _summarize_prediction_output(ro, track_outputs, interval_meta=interval_meta, condition_label=c or cc_name)
                for ro, c in zip(ref_outs, cond_iter)
            ]
            result["tracks"] = _merge_summarized_modalities(summaries)

    elif mode == "interval":
        assert interval_meta is not None
        iv = genome.Interval(
            chromosome=interval_meta["chromosome"],
            start=interval_meta["start"],
            end=interval_meta["end"],
            strand=interval_meta.get("strand", "."),
        )
        cond_iter = v2_conditions if (resolved_api_ver == "v2" and cc_adata is None) else [None]
        raw_outs = []
        for c in cond_iter:
            if resolved_api_ver == "v2":
                ro = client.predict_interval(
                    interval=iv, organism=org_enum, requested_outputs=out_enums, **_cond_kwargs(c)
                )
            else:
                ro = client.predict_interval(
                    interval=iv, organism=org_enum, requested_outputs=out_enums, ontology_terms=ontologies
                )
            raw_outs.append(_apply_output_filters(ro, strand=strand_filter, observed_only=obs_only))

        if "CELL_EMBEDDINGS" in track_outputs and raw_outs:
            ce_val = getattr(raw_outs[0], "cell_embeddings", None)
            if ce_val is not None:
                result["cell_embeddings"] = _summarize_cell_embeddings(ce_val, adata=cc_adata, condition_name=cc_name)

        result["interval"] = interval_meta
        result["tracks"] = _merge_summarized_modalities([
            _summarize_prediction_output(ro, track_outputs, interval_meta=interval_meta, condition_label=c or cc_name)
            for ro, c in zip(raw_outs, cond_iter)
        ])

        if _to_bool(run_interval_scorers, default=False) and is_mod is not None and hasattr(client, "score_interval"):
            try:
                rec_iv = _resolve_interval_scorers(
                    is_mod,
                    dna_client,
                    interval_scorers,
                    width=interval_scorer_width,
                    aggregation=interval_scorer_agg,
                    interval_width=effective_len,
                    cell_conditioning=cc_adata is not None,
                )
                if rec_iv:
                    if resolved_api_ver == "v2":
                        all_iv_scores = []
                        for c in cond_iter:
                            sc_res = client.score_interval(
                                interval=iv, interval_scorers=rec_iv, organism=org_enum, **_cond_kwargs(c)
                            )
                            all_iv_scores.append(sc_res)
                        iv_scores = all_iv_scores if len(all_iv_scores) > 1 else all_iv_scores[0]
                    else:
                        iv_scores = client.score_interval(interval=iv, interval_scorers=rec_iv, organism=org_enum)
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
        cond_iter = v2_conditions if (resolved_api_ver == "v2" and cc_adata is None) else [None]
        ref_summaries = []
        alt_summaries = []
        delta_list = []
        first_ref = None
        for c in cond_iter:
            if resolved_api_ver == "v2":
                raw_var_out = client.predict_variant(
                    interval=iv, variant=var, organism=org_enum, requested_outputs=out_enums, **_cond_kwargs(c)
                )
            else:
                raw_var_out = client.predict_variant(
                    interval=iv, variant=var, organism=org_enum, requested_outputs=out_enums, ontology_terms=ontologies
                )
            ref_out = _apply_output_filters(raw_var_out.reference, strand=strand_filter, observed_only=obs_only)
            alt_out = _apply_output_filters(raw_var_out.alternate, strand=strand_filter, observed_only=obs_only)
            if first_ref is None:
                first_ref = ref_out
            ref_summaries.append(
                _summarize_prediction_output(
                    ref_out, track_outputs, alt_output_obj=alt_out, interval_meta=interval_meta,
                    variant_pos=v0["position"], zoom_bp=zoom_window_bp, variant_obj=var,
                    condition_label=c or cc_name,
                )
            )
            alt_summaries.append(
                _summarize_prediction_output(
                    alt_out, track_outputs, interval_meta=interval_meta,
                    variant_pos=v0["position"], zoom_bp=zoom_window_bp,
                    condition_label=c or cc_name,
                )
            )
            delta_list.append(_summarize_variant_deltas(ref_out, alt_out, track_outputs))

        if "CELL_EMBEDDINGS" in track_outputs and first_ref is not None:
            ce_val = getattr(first_ref, "cell_embeddings", None)
            if ce_val is not None:
                result["cell_embeddings"] = _summarize_cell_embeddings(ce_val, adata=cc_adata, condition_name=cc_name)

        result["interval"] = interval_meta
        result["variant"] = v0
        result["reference_tracks"] = _merge_summarized_modalities(ref_summaries)
        result["alternate_tracks"] = _merge_summarized_modalities(alt_summaries)
        result["variant_effects"] = _merge_variant_deltas(delta_list)

        if _to_bool(run_variant_scorers, default=True) and vs_mod is not None and hasattr(client, "score_variant"):
            try:
                scorers = _resolve_variant_scorers(
                    vs_mod,
                    org_enum,
                    _with_derived_scorers(variant_scorers, derived_outputs),
                    requested_outputs=outputs,
                    cell_conditioning=cc_adata is not None,
                    include_active=inc_active,
                )
                if scorers:
                    if resolved_api_ver == "v2":
                        all_v_scores = [
                            client.score_variant(
                                interval=iv, variant=var, variant_scorers=scorers, organism=org_enum, **_cond_kwargs(c)
                            )
                            for c in cond_iter
                        ]
                        v_scores = all_v_scores if len(all_v_scores) > 1 else all_v_scores[0]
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
        scorers = _resolve_variant_scorers(
            vs_mod,
            org_enum,
            variant_scorers,
            cell_conditioning=cc_adata is not None,
            include_active=inc_active,
        )
        result["variants"] = variants_meta
        result["variant"] = variants_meta[0]
        result["interval"] = interval_meta
        cond_iter = v2_conditions if (resolved_api_ver == "v2" and cc_adata is None) else [None]

        if len(variants_meta) == 1 and len(cond_iter) == 1:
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
                    interval=iv, variant=var, variant_scorers=scorers, organism=org_enum, **_cond_kwargs(cond_iter[0])
                )
            else:
                v_scores = client.score_variant(
                    interval=iv, variant=var, variant_scorers=scorers, organism=org_enum
                )
        else:
            iv_list = []
            var_list = []
            cond_list = []
            for vm in variants_meta:
                c_i, s_i, e_i, st_i = _build_interval_coords(
                    vm["chromosome"], None, None, effective_len, center_pos=vm["position"], strand=strand_filter
                )
                iv_item = genome.Interval(chromosome=c_i, start=s_i, end=e_i, strand=st_i)
                var_item = genome.Variant(
                    chromosome=vm["chromosome"],
                    position=vm["position"],
                    reference_bases=vm["reference_bases"],
                    alternate_bases=vm["alternate_bases"],
                )
                for c in cond_iter:
                    iv_list.append(iv_item)
                    var_list.append(var_item)
                    cond_list.append(c)
            if resolved_api_ver == "v2":
                if cc_adata is not None:
                    v_scores = client.score_variants(
                        intervals=iv_list,
                        variants=var_list,
                        cell_conditionings=[cc_adata] * len(var_list),
                        cell_condition_names=[cc_name] * len(var_list),
                        variant_scorers=scorers,
                        organism=org_enum,
                        progress_bar=False,
                    )
                else:
                    v_scores = client.score_variants(
                        intervals=iv_list,
                        variants=var_list,
                        conditions=cond_list,
                        variant_scorers=scorers,
                        organism=org_enum,
                        progress_bar=False,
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
        scorers = _resolve_variant_scorers(
            vs_mod, org_enum, [scorer_key], cell_conditioning=cc_adata is not None
        )[:1]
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
                interval=iv,
                ism_interval=ism_iv,
                variant_scorers=scorers,
                interval_variant=iv_variant,
                organism=org_enum,
                progress_bar=False,
                **_cond_kwargs(v2_condition),
            )
        else:
            raw_ism = client.score_ism_variants(
                interval=iv,
                ism_interval=ism_iv,
                variant_scorers=scorers,
                interval_variant=iv_variant,
                organism=org_enum,
                progress_bar=False,
            )
        result["interval"] = interval_meta
        result["ism"] = _summarize_ism_output(raw_ism, ism_meta, ism_mod, scorer_name=scorer_key)

    elif mode == "gradients":
        if not hasattr(client, "predict_interval_gradients"):
            raise RuntimeError("predict_interval_gradients requires AlphaGenome 2 (API v2).")
        grad_key = str(gradient_output or "RNA_SEQ").strip().upper()
        if grad_key == "SC_GENE_EXPRESSION_DENOISED" and cc_adata is None:
            raise ValueError(
                "SC_GENE_EXPRESSION_DENOISED gradients require single-cell expression conditioning (`cell_conditioning`)."
            )
        if not hasattr(dna_client.OutputType, grad_key):
            grad_key = "RNA_SEQ"
        grad_enum = getattr(dna_client.OutputType, grad_key)
        cond_iter = v2_conditions if cc_adata is None else [None]

        grad_summaries: List[Dict[str, Any]] = []
        for gid in gene_ids[:6]:
            for c in cond_iter:
                raw_grad = client.predict_interval_gradients(
                    gene_id=gid,
                    organism=org_enum,
                    requested_output=grad_enum,
                    sequence_length=effective_len,
                    **_cond_kwargs(c),
                )
                grad_summaries.append(_summarize_gradients_output(raw_grad, condition_label=c or cc_name))

        primary_grad = grad_summaries[0]
        result["gene_id"] = clean_gene_id
        result["gene_ids"] = gene_ids[:6]
        if primary_grad.get("interval"):
            result["interval"] = primary_grad["interval"]
        result["gradients"] = primary_grad
        if len(grad_summaries) > 1:
            result["gradients_batch"] = grad_summaries

    if derived_outputs:
        result["derived_outputs"] = derived_outputs
        if mode not in ("variant", "score_variant") or (
            "variant_scores" not in result and "variant_scores_warning" not in result
        ):
            warnings_list.append(
                "Polyadenylation is a variant-effect score (paQTL, derived from RNA-seq): it is only computed in "
                "Variant mode with quantitative scoring enabled, or in Batch Variant Scoring."
            )

    if warnings_list:
        existing_w = result.get("warning")
        joined_w = " ".join(warnings_list)
        result["warning"] = f"{existing_w} {joined_w}" if existing_w else joined_w

    result["imputation_summary"] = _summarize_imputation_counts(result)
    result["elapsed_seconds"] = round(time.monotonic() - t0, 3)
    return result


# ---------------------------------------------------------------------------
# Export helpers (TSV, BedGraph, BED6, Enhancers BED, Embeddings TSV, PNG)
# ---------------------------------------------------------------------------
def build_variant_scores_tsv(output: Dict[str, Any]) -> Optional[str]:
    vs = output.get("variant_scores") or output.get("interval_scores") or {}
    rows = vs.get("rows") or []
    if not rows:
        return None
    preferred = [
        "variant_id", "variant", "scored_interval", "gene_name", "gene_id", "gene_type",
        "gene_strand", "cpg_position", "output_type", "variant_scorer", "interval_scorer",
        "track_name", "track_strand", "imputation_mode", "biosample_name", "biosample_curie",
        "ontology_curie", "biosample_type", "Assay title", "histone_mark", "transcription_factor",
        "raw_score", "quantile_score",
    ]
    seen = set()
    cols: List[str] = []
    for k in preferred:
        if any(k in r for r in rows):
            cols.append(k)
            seen.add(k)
    for r in rows:
        for k in r.keys():
            if k not in seen and k != "target_label":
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
        if not chrom or chrom == "custom_dna":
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
            safe_name = re.sub(r'["\r\n]+', " ", f"AlphaGenome2 {mod} {label}{suffix}")[:80]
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
    lines = ['track name="AlphaGenome2 Splice Junctions" description="Predicted splice junctions"']
    for idx, j in enumerate(juncs, 1):
        chrom = j.get("chromosome") or (output.get("interval") or {}).get("chromosome") or "chr1"
        name = f"junc_{idx}_{j.get('biosample_name') or j.get('name') or 'track'}".replace(" ", "_")
        score = j.get("delta") if j.get("delta") is not None else j.get("score", 0.0)
        strand = j.get("strand") if j.get("strand") in ("+", "-") else "."
        lines.append(f"{chrom}\t{int(j['start'])}\t{int(j['end'])}\t{name}\t{score}\t{strand}")
    return "\n".join(lines) + "\n"


def build_enhancers_bed(output: Dict[str, Any]) -> Optional[str]:
    """Generate a BED6 file of AlphaGenome 2 candidate enhancers called from E2G input gradients."""
    grad = output.get("gradients")
    if not isinstance(grad, dict):
        return None
    peaks = grad.get("top_enhancer_peaks") or []
    if not peaks:
        return None
    iv = grad.get("interval") or output.get("interval") or {}
    default_chrom = iv.get("chromosome") or ""
    gene_lbl = (grad.get("target_gene") or {}).get("gene_name") or output.get("gene_id") or "gene"
    lines = [f'track name="AlphaGenome2 Enhancers ({gene_lbl})" description="E2G gradient candidate enhancers"']
    for idx, p in enumerate(peaks, 1):
        chrom = p.get("chromosome") or default_chrom
        if not chrom:
            continue
        st = int(p.get("start") if p.get("start") is not None else max(0, int(p["position"]) - 250))
        en = int(p.get("end") if p.get("end") is not None else st + 500)
        score = p.get("gradient_score") if p.get("gradient_score") is not None else p.get("saliency", 0.0)
        direction = p.get("direction") or "activating"
        name = f"enh_{idx}_{gene_lbl}_{direction}"
        strand = "+" if direction == "activating" else "-"
        lines.append(f"{chrom}\t{st}\t{en}\t{name}\t{score}\t{strand}")
    return ("\n".join(lines) + "\n") if len(lines) > 1 else None


def build_embeddings_tsv(output: Dict[str, Any]) -> Optional[str]:
    """Generate a TSV file of AlphaGenome 2 single-cell embeddings & 2D PCA coordinates."""
    ce = output.get("cell_embeddings")
    if not isinstance(ce, dict) or not ce.get("cells"):
        return None
    cells = ce["cells"]
    n_prev = len(cells[0].get("embedding_preview") or [])
    cols = ["cell_id", "label", "pc1", "pc2", "total_umi", "detected_genes", "embedding_norm"] + [
        f"dim_{i}" for i in range(n_prev)
    ]
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter="\t")
    writer.writerow(cols)
    for c in cells:
        prev = c.get("embedding_preview") or []
        writer.writerow([
            c.get("cell_id", ""),
            c.get("label", ""),
            c.get("pc1", ""),
            c.get("pc2", ""),
            c.get("total_umi", ""),
            c.get("detected_genes", ""),
            c.get("embedding_norm", ""),
            *[prev[i] if i < len(prev) else "" for i in range(n_prev)],
        ])
    return buf.getvalue()


def build_ism_tsv(output: Dict[str, Any]) -> Optional[str]:
    ism_data = output.get("ism")
    if not isinstance(ism_data, dict) or not ism_data.get("matrix"):
        return None
    iv = ism_data.get("ism_interval") or {}
    chrom = iv.get("chromosome", "")
    start = int(iv.get("start", 0))
    ref_seq = ism_data.get("reference_sequence") or ""
    lines = ["chromosome\tposition_1based\tref_base\tA\tC\tG\tT\timportance\tref_logo_score"]
    for i, row in enumerate(ism_data["matrix"]):
        ref_b = ref_seq[i] if i < len(ref_seq) else "N"
        imp = (ism_data.get("position_importance") or [0.0] * len(ism_data["matrix"]))[i]
        logo = (ism_data.get("logo_scores") or [0.0] * len(ism_data["matrix"]))[i]
        lines.append(f"{chrom}\t{start + i + 1}\t{ref_b}\t{row[0]}\t{row[1]}\t{row[2]}\t{row[3]}\t{imp}\t{logo}")
    return "\n".join(lines) + "\n"


def render_summary_plot_png(output: Dict[str, Any]) -> Optional[bytes]:
    """Render a clean headless matplotlib summary figure (tracks / scores / contact / ISM / signed gradients / cells)."""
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
        vs_rows = ((output.get("variant_scores") or output.get("interval_scores") or {}).get("rows") or [])
        ce_data = output.get("cell_embeddings")

        show_scores_bar = bool(vs_rows) and (len(panels) <= 3)
        show_cells = bool(isinstance(ce_data, dict) and ce_data.get("cells"))

        if not panels and not ism_data and not grad_data and not show_scores_bar and not show_cells:
            return None

        n_rows = (
            len(panels)
            + (1 if show_scores_bar else 0)
            + (1 if ism_data else 0)
            + (1 if grad_data else 0)
            + (1 if show_cells else 0)
        )
        fig, axes = plt.subplots(n_rows, 1, figsize=(11.0, max(3.0, 2.35 * n_rows)), dpi=150)
        if n_rows == 1:
            axes = [axes]
        fig.patch.set_facecolor("#0b1120")
        api_badge = "AlphaGenome 2 (v2)" if output.get("api_version") == "v2" else f"AlphaGenome ({output.get('api_version', 'v1')})"
        cond_txt = f" · {output.get('condition')}" if output.get("condition") else ""
        fig.suptitle(f"{api_badge} · {output.get('mode', '').upper()} · {output.get('organism', '')}{cond_txt}",
                     color="#e2e8f0", fontsize=11, fontweight="bold", y=0.995)

        ax_idx = 0
        var_pos = (output.get("variant") or {}).get("position")
        mod_colors = {
            "RNA_SEQ": "#38bdf8", "CAGE": "#22d3ee", "DNASE": "#10b981", "ATAC": "#14b8a6",
            "CHIP_HISTONE": "#a78bfa", "CHIP_TF": "#f59e0b", "METHYLATION": "#f472b6",
            "SPLICE_SITES": "#fb923c", "SPLICE_SITE_USAGE": "#fdba74", "SC_ATAC": "#818cf8",
        }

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
            col_c = mod_colors.get(mod, "#38bdf8")
            ax.plot(xs, ref_p, color=col_c, lw=1.45, label="Reference" if alt_p else mod)
            if not alt_p:
                ax.fill_between(xs, ref_p, color=col_c, alpha=0.18)
            if alt_p and len(alt_p) == n:
                ax.plot(xs, alt_p, color="#fb7185", lw=1.35, alpha=0.92, label="Alternate")
            if var_pos and iv and iv["start"] <= var_pos <= iv["end"]:
                ax.axvline(var_pos, color="#f59e0b", ls="--", lw=1.1, alpha=0.9)
            lbl = tr.get("biosample_name") or tr.get("name") or mod
            imp_tag = f" [{tr['imputation_mode']}]" if tr.get("imputation_mode") else ""
            ax.set_title(f"{mod} — {lbl}{imp_tag}", color="#f8fafc", fontsize=9.5, loc="left")
            ax.tick_params(colors="#94a3b8", labelsize=8)
            ax.grid(color="#1e293b", lw=0.6)
            for sp in ax.spines.values():
                sp.set_color("#334155")
            if alt_p:
                ax.legend(loc="upper right", fontsize=8, facecolor="#0f172a", edgecolor="#334155", labelcolor="#e2e8f0")

        if show_scores_bar:
            ax = axes[ax_idx]
            ax_idx += 1
            ax.set_facecolor("#111827")
            top = vs_rows[:10][::-1]
            labels_s = [
                f"{r.get('output_type', '')}: {r.get('target_label') or r.get('gene_name') or r.get('biosample_name') or r.get('track_name') or ''}"[:44]
                for r in top
            ]
            use_q = any(r.get("quantile_score") is not None for r in top)
            vals_s = [float(r.get("quantile_score") if (use_q and r.get("quantile_score") is not None) else (r.get("raw_score") or 0.0)) for r in top]
            colors_s = ["#10b981" if v >= 0 else "#fb7185" for v in vals_s]
            ax.barh(range(len(vals_s)), vals_s, color=colors_s, height=0.65)
            ax.axvline(0, color="#64748b", lw=0.9)
            ax.set_yticks(range(len(labels_s)))
            ax.set_yticklabels(labels_s, color="#e2e8f0", fontsize=7.5)
            ax.set_title("Top Variant / Interval Scores (" + ("Quantile" if use_q else "Raw Score") + ")", color="#f8fafc", fontsize=9.5, loc="left")
            ax.tick_params(colors="#94a3b8", labelsize=8)
            for sp in ax.spines.values():
                sp.set_color("#334155")

        if ism_data and ism_data.get("matrix"):
            ax = axes[ax_idx]
            ax_idx += 1
            mat = np.asarray(ism_data["matrix"], dtype=float).T
            vmax = max(1e-4, float(np.abs(mat).max()))
            ax.imshow(mat, aspect="auto", cmap="RdBu_r", vmin=-vmax, vmax=vmax)
            ax.set_yticks([0, 1, 2, 3])
            ax.set_yticklabels(["A", "C", "G", "T"], color="#f8fafc", fontsize=8)
            ax.set_title(f"ISM Attribution ({ism_data.get('scorer', 'DNASE')})", color="#f8fafc", fontsize=9.5, loc="left")
            ax.tick_params(colors="#94a3b8", labelsize=8)

        if grad_data and (grad_data.get("binned_signed_saliency") or grad_data.get("binned_saliency")):
            ax = axes[ax_idx]
            ax_idx += 1
            ax.set_facecolor("#111827")
            sal = grad_data.get("binned_signed_saliency") or grad_data["binned_saliency"]
            arr_s = np.asarray(sal, dtype=float)
            iv = grad_data.get("interval")
            xs = np.linspace(iv["start"], iv["end"], len(arr_s)) if (iv and len(arr_s) > 1) else np.arange(len(arr_s))
            ax.fill_between(xs, np.maximum(0, arr_s), 0, color="#10b981", alpha=0.55, label="Activating (+)")
            ax.fill_between(xs, np.minimum(0, arr_s), 0, color="#fb7185", alpha=0.55, label="Repressive (−)")
            ax.axhline(0, color="#475569", lw=0.8)
            if grad_data.get("tss_position"):
                ax.axvline(grad_data["tss_position"], color="#f59e0b", ls="--", lw=1.0, label="TSS")
            g_lbl = (grad_data.get("target_gene") or {}).get("gene_name") or output.get("gene_id", "")
            ax.set_title(f"E2G Input Gradients — {g_lbl} ({grad_data.get('output_type', '')})", color="#f8fafc", fontsize=9.5, loc="left")
            ax.tick_params(colors="#94a3b8", labelsize=8)
            ax.legend(loc="upper right", fontsize=7.5, facecolor="#0f172a", edgecolor="#334155", labelcolor="#e2e8f0")
            for sp in ax.spines.values():
                sp.set_color("#334155")

        if show_cells:
            ax = axes[ax_idx]
            ax.set_facecolor("#111827")
            cells = ce_data["cells"]
            xs = [c["pc1"] for c in cells]
            ys = [c["pc2"] for c in cells]
            ax.scatter(xs, ys, c="#38bdf8", s=24, alpha=0.85, edgecolors="#0f172a", linewidths=0.4)
            ax.set_title(
                f"Single-Cell Latent Embeddings PCA ({ce_data.get('num_cells', 0)} cells × {ce_data.get('latent_dim', 0)} dims)",
                color="#f8fafc", fontsize=9.5, loc="left",
            )
            ax.set_xlabel(f"PC1 ({ce_data.get('variance_explained_pc1', 0)}%)", color="#94a3b8", fontsize=8)
            ax.set_ylabel(f"PC2 ({ce_data.get('variance_explained_pc2', 0)}%)", color="#94a3b8", fontsize=8)
            ax.tick_params(colors="#94a3b8", labelsize=8)
            for sp in ax.spines.values():
                sp.set_color("#334155")

        fig.tight_layout(rect=[0, 0, 1, 0.97])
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

    ebed = build_enhancers_bed(output)
    if ebed:
        artifacts.append({
            "filename": f"alphagenome_{job_prefix}_enhancers.bed",
            "display_name": "E2G Candidate Enhancers (BED)",
            "type": "bed",
            "content_b64": base64.b64encode(ebed.encode("utf-8")).decode("ascii"),
        })

    ism_tsv = build_ism_tsv(output)
    if ism_tsv:
        artifacts.append({
            "filename": f"alphagenome_{job_prefix}_ism.tsv",
            "display_name": "ISM Attribution Matrix (TSV)",
            "type": "tsv",
            "content_b64": base64.b64encode(ism_tsv.encode("utf-8")).decode("ascii"),
        })

    emb_tsv = build_embeddings_tsv(output)
    if emb_tsv:
        artifacts.append({
            "filename": f"alphagenome_{job_prefix}_embeddings.tsv",
            "display_name": "Single-Cell Latent Embeddings (TSV)",
            "type": "tsv",
            "content_b64": base64.b64encode(emb_tsv.encode("utf-8")).decode("ascii"),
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
    """Process one AlphaGenome 2 job (called by inprocess_runner or standalone worker)."""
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
        elif params.get("cell_conditioning_path") or params.get("cell_conditioning_json"):
            mode = "encode_cells"

    try:
        output = call_alphagenome_api(
            prediction_mode=mode,
            api_version=params.get("api_version") or DEFAULT_API_VERSION,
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
            include_active_scorers=params.get("include_active_scorers", False),
            run_interval_scorers=params.get("run_interval_scorers", False),
            interval_scorers=params.get("interval_scorers"),
            interval_scorer_width=params.get("interval_scorer_width"),
            interval_scorer_agg=str(params.get("interval_scorer_agg") or "MEAN"),
            ism_interval=str(params.get("ism_interval") or ""),
            ism_width=params.get("ism_width", 32),
            ism_scorer=str(params.get("ism_scorer") or "DNASE"),
            gene_id=str(params.get("gene_id") or ""),
            gradient_output=str(params.get("gradient_output") or "RNA_SEQ"),
            zoom_bp=params.get("zoom_bp", 4096),
            cell_conditioning_path=str(params.get("cell_conditioning_path") or ""),
            cell_conditioning_json=params.get("cell_conditioning_json"),
            cell_condition_name=str(params.get("cell_condition_name") or ""),
        )
        encoded = base64.b64encode(json.dumps(output, indent=2).encode("utf-8")).decode("ascii")
        tracks = output.get("reference_tracks") or output.get("tracks") or {}
        job_prefix = job_id[:8]
        artifacts = _build_job_artifacts(output, job_prefix)
        v_scores = output.get("variant_scores") or output.get("interval_scores") or {}
        return {
            "status": "success",
            "job_id": job_id,
            "worker_id": worker_id,
            "output_file_content": encoded,
            "output_filename": f"alphagenome_{job_prefix}.json",
            "artifacts": artifacts,
            "metrics": {
                "model": "alphagenome",
                "model_family": output.get("model_family"),
                "backend": output.get("backend"),
                "api_version": output.get("api_version"),
                "model_version": output.get("model_version"),
                "mode": output.get("mode"),
                "organism": output.get("organism"),
                "condition": output.get("condition"),
                "conditions": output.get("conditions"),
                "sequence_length": output.get("sequence_length"),
                "modalities_returned": sorted(tracks.keys()) if isinstance(tracks, dict) else [],
                "variant_scores_count": v_scores.get("total_scores", 0),
                "imputation_summary": output.get("imputation_summary"),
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
