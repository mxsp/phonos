"""Self-hosted Google DeepMind AlphaGenome JAX model server behind a Phonos JSON API.

Uses the official ``google-deepmind/alphagenome_research`` JAX runtime and downloads
gated checkpoints from Hugging Face (``google/alphagenome-all-folds`` by default)
into ``/cache/huggingface`` on first start using ``HF_TOKEN``.

Endpoint: ``POST /biology/deepmind/alphagenome/predict``
"""
from __future__ import annotations

import math
import os
import re
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from phonos_server import create_app

try:
    from phonos_server import set_progress
except ImportError:  # unit-test stubs that only expose create_app
    def set_progress(**_kw):
        pass

API_PATH = "/biology/deepmind/alphagenome/predict"
FOLD = os.environ.get("PHONOS_ALPHAGENOME_FOLD", "all_folds").strip() or "all_folds"
MAX_TRACKS = max(1, min(256, int(os.environ.get("PHONOS_ALPHAGENOME_MAX_TRACKS", "24") or "24")))
GENOME_DIR = os.environ.get("PHONOS_ALPHAGENOME_GENOME_DIR", "/cache/genomes")

VALID_LENGTHS: Tuple[int, ...] = (16384, 131072, 524288, 1048576)
VALID_FOLDS = {"all_folds", "fold_0", "fold_1", "fold_2", "fold_3"}
SUPPORTED_OUTPUT_TYPES: Tuple[str, ...] = (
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
SUPPORTED_ORGANISMS = {
    "HOMO_SAPIENS": "HOMO_SAPIENS",
    "HUMAN": "HOMO_SAPIENS",
    "HG38": "HOMO_SAPIENS",
    "MUS_MUSCULUS": "MUS_MUSCULUS",
    "MOUSE": "MUS_MUSCULUS",
    "MM10": "MUS_MUSCULUS",
}
LINKS = {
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
)

_MODEL: Any = None


def _clean_dna(raw: str) -> str:
    lines = [ln.strip() for ln in (raw or "").splitlines() if ln.strip() and not ln.strip().startswith(">")]
    return re.sub(r"\s+", "", "".join(lines)).upper()


def _pick_length(seq_len: int, requested: Any = None) -> int:
    req_int: Optional[int] = None
    if requested not in (None, ""):
        try:
            req_int = int(str(requested).strip())
        except (TypeError, ValueError):
            req_int = None
    if req_int in VALID_LENGTHS and req_int >= seq_len:
        return req_int
    for cand in VALID_LENGTHS:
        if cand >= seq_len:
            return cand
    raise ValueError(f"Sequence length {seq_len:,} exceeds AlphaGenome max window ({VALID_LENGTHS[-1]:,} bp).")


def _parse_interval_str(raw: str) -> Dict[str, Any]:
    m = _INTERVAL_STR_RE.match(str(raw or ""))
    if not m:
        raise ValueError(f"Invalid interval_str '{raw}'. Expected format like 'chr22:35677410-36725986:+'.")
    s = int(m.group(2).replace(",", ""))
    e = int(m.group(3).replace(",", ""))
    if s < 0 or e <= s:
        raise ValueError(f"Invalid interval_str '{raw}': end must exceed start >= 0.")
    return {"chromosome": m.group(1), "start": s, "end": e, "strand": m.group(4) or "."}


def _parse_variant_str(raw: str) -> Dict[str, Any]:
    m = _VARIANT_COLON_RE.match(str(raw or ""))
    if not m:
        raise ValueError(f"Invalid variant_str '{raw}'. Expected format like 'chr22:36201698:A>C'.")
    pos = int(m.group(2).replace(",", ""))
    if pos < 1:
        raise ValueError(f"Invalid variant_str '{raw}': position must be >= 1.")
    return {
        "chromosome": m.group(1),
        "position": pos,
        "reference_bases": m.group(3).upper(),
        "alternate_bases": m.group(4).upper(),
        "label": f"{m.group(1)}:{pos}:{m.group(3).upper()}>{m.group(4).upper()}",
    }


def parse(body: Dict[str, Any]) -> Dict[str, Any]:
    """Validate and normalize an incoming prediction payload."""
    if not isinstance(body, dict):
        raise ValueError("Request body must be a JSON object.")
    mode = str(body.get("prediction_mode") or "sequence").strip().lower()
    if mode not in ("sequence", "interval", "variant"):
        raise ValueError(f"Unsupported prediction_mode '{mode}'. Choose sequence, interval, or variant.")

    raw_org = str(body.get("organism") or "HOMO_SAPIENS").strip().upper().replace("-", "_").replace(" ", "_")
    if raw_org not in SUPPORTED_ORGANISMS:
        raise ValueError(f"Unsupported organism '{raw_org}'. Use HOMO_SAPIENS or MUS_MUSCULUS.")
    organism = SUPPORTED_ORGANISMS[raw_org]

    raw_outputs = body.get("requested_outputs")
    if raw_outputs is None or raw_outputs == "":
        outputs = ["RNA_SEQ", "DNASE"]
    elif isinstance(raw_outputs, str):
        outputs = [p.strip().upper() for p in re.split(r"[,;\s]+", raw_outputs) if p.strip()]
    elif isinstance(raw_outputs, (list, tuple)):
        outputs = [str(p).strip().upper() for p in raw_outputs if str(p).strip()]
    else:
        raise ValueError("requested_outputs must be a list or comma-separated string.")
    bad_out = [o for o in outputs if o not in SUPPORTED_OUTPUT_TYPES]
    if bad_out:
        raise ValueError(f"Unsupported output type(s): {', '.join(bad_out)}.")
    outputs = list(dict.fromkeys(outputs)) or ["RNA_SEQ", "DNASE"]

    raw_ont = body.get("ontology_terms")
    if isinstance(raw_ont, str):
        ontology_terms = [t.strip() for t in re.split(r"[,;\n]+", raw_ont) if t.strip()] or None
    elif isinstance(raw_ont, (list, tuple)):
        ontology_terms = [str(t).strip() for t in raw_ont if str(t).strip()] or None
    else:
        ontology_terms = None

    strand = str(body.get("strand") or "all").strip().lower()
    if strand not in ("all", "+", "-", "."):
        strand = "all"
    try:
        zoom_bp = max(256, min(1048576, int(body.get("zoom_bp") or 4096)))
    except (TypeError, ValueError):
        zoom_bp = 4096

    parsed: Dict[str, Any] = {
        "prediction_mode": mode,
        "organism": organism,
        "requested_outputs": outputs,
        "ontology_terms": ontology_terms,
        "strand": strand,
        "zoom_bp": zoom_bp,
    }

    if mode == "sequence":
        cleaned = _clean_dna(str(body.get("sequence") or ""))
        if not cleaned:
            raise ValueError("Provide a non-empty DNA sequence (A/C/G/T/N).")
        bad_chars = sorted(set(cleaned) - set("ACGTN"))
        if bad_chars:
            raise ValueError(f"Invalid DNA characters: {', '.join(bad_chars)}.")
        target_len = _pick_length(len(cleaned), body.get("sequence_length"))
        padded = cleaned.center(target_len, "N") if len(cleaned) < target_len else cleaned
        parsed["sequence"] = padded
        parsed["input_sequence_length"] = int(body.get("input_sequence_length") or len(cleaned))
        parsed["sequence_length"] = target_len
        return parsed

    # Support one-line variant_str / interval_str alongside discrete fields
    parsed_var = None
    if mode == "variant" and str(body.get("variant_str") or "").strip():
        first_line = str(body["variant_str"]).strip().splitlines()[0].strip()
        parsed_var = _parse_variant_str(first_line)

    parsed_iv = None
    if str(body.get("interval_str") or "").strip():
        parsed_iv = _parse_interval_str(str(body["interval_str"]))

    chrom = (parsed_iv["chromosome"] if parsed_iv else "") or str(body.get("chromosome") or "").strip() or (parsed_var["chromosome"] if parsed_var else "")
    if not chrom:
        raise ValueError("chromosome or interval_str/variant_str is required for interval and variant modes.")
    target_len = _pick_length(1, body.get("sequence_length") or 16384)
    start_raw = parsed_iv["start"] if parsed_iv else body.get("interval_start")
    end_raw = parsed_iv["end"] if parsed_iv else body.get("interval_end")
    iv_strand = parsed_iv.get("strand", ".") if parsed_iv else (strand if strand in ("+", "-", ".") else ".")

    vpos = (parsed_var["position"] if parsed_var else (int(body["variant_position"]) if mode == "variant" and body.get("variant_position") not in (None, "") else None))
    if mode == "variant" and vpos is None:
        raise ValueError("variant_position or variant_str is required for variant mode.")

    start_i = int(start_raw) if start_raw not in (None, "") else None
    end_i = int(end_raw) if end_raw not in (None, "") else None
    if start_i is None and end_i is None:
        if vpos is None:
            raise ValueError("Provide interval_str or interval_start and interval_end.")
        start_i = max(0, vpos - target_len // 2)
        end_i = start_i + target_len
    elif start_i is not None and end_i is None:
        end_i = start_i + target_len
    elif start_i is None and end_i is not None:
        start_i = max(0, end_i - target_len)
    if start_i < 0 or end_i <= start_i:
        raise ValueError("Invalid interval bounds: interval_end must exceed interval_start >= 0.")

    width = end_i - start_i
    if width not in VALID_LENGTHS:
        chosen = _pick_length(width, body.get("sequence_length"))
        mid = (start_i + end_i) // 2
        start_i = max(0, mid - chosen // 2)
        end_i = start_i + chosen

    parsed["interval"] = {"chromosome": chrom, "start": start_i, "end": end_i, "strand": iv_strand}
    parsed["sequence_length"] = end_i - start_i
    if mode == "variant":
        if parsed_var:
            parsed["variant"] = parsed_var
        else:
            ref_b = str(body.get("reference_bases") or "").strip().upper()
            alt_b = str(body.get("alternate_bases") or "").strip().upper()
            if not ref_b or not alt_b or set(ref_b) - set("ACGTN") or set(alt_b) - set("ACGTN"):
                raise ValueError("Valid reference_bases and alternate_bases (A/C/G/T/N) are required for variant mode.")
            parsed["variant"] = {
                "chromosome": chrom,
                "position": vpos,
                "reference_bases": ref_b,
                "alternate_bases": alt_b,
                "label": f"{chrom}:{vpos}:{ref_b}>{alt_b}",
            }
    return parsed


def _downsample_1d(col: Any, bins: int) -> List[float]:
    try:
        import numpy as np

        n = len(col)
        if n == 0 or bins <= 0:
            return []
        b = min(bins, n)
        edges = np.linspace(0, n, b + 1, dtype=int)
        return [round(float(np.nanmean(col[edges[i]:max(edges[i] + 1, edges[i + 1])])), 5) for i in range(b)]
    except Exception:  # noqa: BLE001
        return []


def _downsample_2d(mat2d: Any, size: int = 48) -> List[List[float]]:
    try:
        import numpy as np

        arr = np.asarray(mat2d, dtype=float)
        if arr.ndim != 2 or arr.shape[0] == 0 or arr.shape[1] == 0:
            return []
        r, c = arr.shape
        tr, tc = min(size, r), min(size, c)
        re_ = np.linspace(0, r, tr + 1, dtype=int)
        ce_ = np.linspace(0, c, tc + 1, dtype=int)
        out = []
        for i in range(tr):
            r0, r1 = int(re_[i]), max(int(re_[i]) + 1, int(re_[i + 1]))
            row = []
            for j in range(tc):
                c0, c1 = int(ce_[j]), max(int(ce_[j]) + 1, int(ce_[j + 1]))
                v = float(np.nanmean(arr[r0:r1, c0:c1]))
                row.append(round(v if math.isfinite(v) else 0.0, 4))
            out.append(row)
        return out
    except Exception:  # noqa: BLE001
        return []


def _extract_meta(meta: Any) -> List[Dict[str, Any]]:
    if meta is not None and hasattr(meta, "to_dict"):
        try:
            return list(meta.to_dict(orient="records"))
        except Exception:  # noqa: BLE001
            return []
    if isinstance(meta, list):
        return [dict(r) for r in meta if isinstance(r, dict)]
    return []


def _copy_meta(src: Dict[str, Any], dst: Dict[str, Any]) -> None:
    for k in _TRACK_META_KEYS:
        v = src.get(k)
        if v is None:
            continue
        if isinstance(v, float) and math.isnan(v):
            continue
        s = str(v).strip()
        if s and s.lower() != "nan":
            dst[k] = s


def _summarize_track(
    track: Any,
    max_tracks: int = MAX_TRACKS,
    profile_bins: int = 256,
    *,
    alt_track: Any = None,
    interval_meta: Optional[Dict[str, Any]] = None,
    variant_pos: Optional[int] = None,
    zoom_bp: int = 4096,
) -> Dict[str, Any]:
    if isinstance(track, dict):
        return track

    # Handle JunctionData cleanly
    if hasattr(track, "junctions"):
        juncs = getattr(track, "junctions", []) or []
        meta_rows = _extract_meta(getattr(track, "metadata", None))
        try:
            import numpy as np
            mat = np.asarray(getattr(track, "values", []), dtype=float)
            alt_mat = np.asarray(getattr(alt_track, "values", []), dtype=float) if alt_track is not None else None
        except Exception:  # noqa: BLE001
            mat, alt_mat = None, None
        rows = []
        for i, j in enumerate(juncs):
            score = 0.0
            best_idx = 0
            if mat is not None and mat.ndim == 2 and i < mat.shape[0] and mat.shape[1] > 0:
                best_idx = int(mat[i].argmax())
                score = float(mat[i, best_idx])
            entry: Dict[str, Any] = {
                "chromosome": str(getattr(j, "chromosome", "")),
                "start": int(getattr(j, "start", 0)),
                "end": int(getattr(j, "end", 0)),
                "width_bp": max(0, int(getattr(j, "end", 0)) - int(getattr(j, "start", 0))),
                "strand": str(getattr(j, "strand", ".")),
                "score": round(score, 6),
            }
            if alt_mat is not None and alt_mat.ndim == 2 and i < alt_mat.shape[0] and best_idx < alt_mat.shape[1]:
                alt_s = float(alt_mat[i, best_idx])
                entry["ref_score"] = round(score, 6)
                entry["alt_score"] = round(alt_s, 6)
                entry["delta"] = round(alt_s - score, 6)
            if best_idx < len(meta_rows):
                _copy_meta(meta_rows[best_idx], entry)
            rows.append(entry)
        rows.sort(key=lambda r: abs(r.get("delta") if alt_track is not None else r.get("score") or 0.0), reverse=True)
        return {
            "kind": "junctions",
            "shape": list(mat.shape) if mat is not None else [],
            "num_junctions": len(juncs),
            "junctions_returned": min(len(rows), 80),
            "junctions": rows[:80],
        }

    values = getattr(track, "values", None)
    try:
        import numpy as np

        arr = np.asarray(values, dtype=float)
        shape = [int(x) for x in arr.shape]
        if arr.ndim == 3 and arr.shape[0] == arr.shape[1]:
            alt_arr = np.asarray(getattr(alt_track, "values", []), dtype=float) if alt_track is not None else None
            meta_rows = _extract_meta(getattr(track, "metadata", None))
            t_out = []
            for idx in range(min(arr.shape[-1], 6)):
                sub = arr[:, :, idx]
                info: Dict[str, Any] = {
                    "track_index": idx,
                    "min": round(float(sub.min()), 5),
                    "max": round(float(sub.max()), 5),
                    "mean": round(float(sub.mean()), 5),
                    "matrix": _downsample_2d(sub, 48),
                }
                if alt_arr is not None and alt_arr.shape == arr.shape:
                    asub = alt_arr[:, :, idx]
                    dsub = asub - sub
                    info["alt_matrix"] = _downsample_2d(asub, 48)
                    info["diff_matrix"] = _downsample_2d(dsub, 48)
                    info["max_abs_diff"] = round(float(np.abs(dsub).max()), 5)
                if idx < len(meta_rows):
                    _copy_meta(meta_rows[idx], info)
                t_out.append(info)
            res = getattr(track, "resolution", None)
            return {
                "kind": "contact_maps",
                "shape": shape,
                "num_positions": shape[0],
                "num_tracks": shape[-1],
                "resolution": int(res) if res is not None else None,
                "interval": interval_meta,
                "tracks_returned": len(t_out),
                "tracks": t_out,
            }
        mat = arr[:, None] if arr.ndim == 1 else (arr.reshape(-1, arr.shape[-1]) if arr.ndim > 2 else arr)
        alt_mat = None
        if alt_track is not None:
            aa = np.asarray(getattr(alt_track, "values", []), dtype=float)
            alt_mat = aa[:, None] if aa.ndim == 1 else (aa.reshape(-1, aa.shape[-1]) if aa.ndim > 2 else aa)
    except Exception:  # noqa: BLE001
        mat = values
        alt_mat = None
        shape = [len(values)] if isinstance(values, list) else []

    meta_rows = _extract_meta(getattr(track, "metadata", None))
    n_positions = shape[0] if shape else 0
    n_tracks = shape[-1] if len(shape) >= 2 else (1 if shape else 0)

    zoom_slice = None
    if variant_pos is not None and interval_meta and n_positions > 0 and zoom_bp > 0:
        iv_s, iv_e = int(interval_meta["start"]), int(interval_meta["end"])
        iv_w = max(1, iv_e - iv_s)
        half = min(zoom_bp // 2, iv_w // 2)
        zs, ze = max(iv_s, int(variant_pos) - half), min(iv_e, int(variant_pos) + half)
        if ze > zs:
            i0 = max(0, min(n_positions - 1, int((zs - iv_s) * n_positions / iv_w)))
            i1 = max(i0 + 1, min(n_positions, int((ze - iv_s) * n_positions / iv_w)))
            zoom_slice = (i0, i1, zs, ze)

    summaries: List[Dict[str, Any]] = []
    for idx in range(min(n_tracks, max_tracks)):
        try:
            col = mat[:, idx]
            mn, mx, mean = float(col.min()), float(col.max()), float(col.mean())
            peak = int(col.argmax())
            binned = _downsample_1d(col, profile_bins)
        except Exception:  # noqa: BLE001
            mn = mx = mean = 0.0
            peak = 0
            binned = []
            col = None
        row_info: Dict[str, Any] = {
            "track_index": idx,
            "min": round(mn, 6),
            "max": round(mx, 6),
            "mean": round(mean, 6),
            "peak_position_index": peak,
            "binned_profile": binned,
        }
        if interval_meta and n_positions > 0:
            row_info["peak_genomic_position"] = int(
                interval_meta["start"] + (peak + 0.5) * (interval_meta["end"] - interval_meta["start"]) / n_positions
            )
        if col is not None and alt_mat is not None and getattr(alt_mat, "shape", None) == getattr(mat, "shape", None):
            acol = alt_mat[:, idx]
            dcol = acol - col
            row_info["alt_min"] = round(float(acol.min()), 6)
            row_info["alt_max"] = round(float(acol.max()), 6)
            row_info["alt_mean"] = round(float(acol.mean()), 6)
            row_info["max_abs_diff"] = round(float(abs(dcol).max()), 6)
            row_info["signed_mean_diff"] = round(float(dcol.mean()), 6)
            row_info["alt_binned_profile"] = _downsample_1d(acol, profile_bins)
            row_info["diff_binned_profile"] = _downsample_1d(dcol, profile_bins)
            if zoom_slice is not None:
                i0, i1, _zs, _ze = zoom_slice
                row_info["zoom_ref_profile"] = _downsample_1d(col[i0:i1], min(160, i1 - i0))
                row_info["zoom_alt_profile"] = _downsample_1d(acol[i0:i1], min(160, i1 - i0))
                row_info["zoom_diff_profile"] = _downsample_1d(dcol[i0:i1], min(160, i1 - i0))
        if idx < len(meta_rows):
            _copy_meta(meta_rows[idx], row_info)
        summaries.append(row_info)

    res = getattr(track, "resolution", None)
    out: Dict[str, Any] = {
        "kind": "tracks",
        "shape": shape,
        "num_positions": n_positions,
        "num_tracks": n_tracks,
        "resolution": int(res) if res is not None else None,
        "profile_bins": len(summaries[0]["binned_profile"]) if summaries else 0,
        "tracks_returned": len(summaries),
        "tracks": summaries,
    }
    if interval_meta:
        out["interval"] = interval_meta
    if zoom_slice is not None and interval_meta:
        out["zoom_interval"] = {"chromosome": interval_meta["chromosome"], "start": zoom_slice[2], "end": zoom_slice[3]}
    return out


def _summarize_output(
    output_obj: Any,
    outputs: Sequence[str],
    *,
    alt_obj: Any = None,
    interval_meta: Optional[Dict[str, Any]] = None,
    variant_pos: Optional[int] = None,
    zoom_bp: int = 4096,
    variant_obj: Any = None,
) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for name in outputs:
        t = getattr(output_obj, name.lower(), None)
        if t is None and isinstance(output_obj, dict):
            t = output_obj.get(name.lower()) or output_obj.get(name)
        if t is None:
            continue
        at = None
        if alt_obj is not None:
            at = getattr(alt_obj, name.lower(), None)
            if at is None and isinstance(alt_obj, dict):
                at = alt_obj.get(name.lower()) or alt_obj.get(name)
            if at is not None and variant_obj is not None and hasattr(at, "align_alternate"):
                try:
                    at = at.align_alternate(variant_obj)
                except Exception:  # noqa: BLE001
                    pass
        out[name] = _summarize_track(
            t, alt_track=at, interval_meta=interval_meta, variant_pos=variant_pos, zoom_bp=zoom_bp
        )
    return out


def _summarize_deltas(ref_obj: Any, alt_obj: Any, outputs: Sequence[str]) -> Dict[str, Any]:
    deltas: Dict[str, Any] = {}
    try:
        import numpy as np
    except Exception:  # noqa: BLE001
        return deltas
    for name in outputs:
        rt = getattr(ref_obj, name.lower(), None)
        at = getattr(alt_obj, name.lower(), None)
        if rt is None or at is None:
            continue
        r_arr = np.asarray(getattr(rt, "values", []), dtype=float)
        a_arr = np.asarray(getattr(at, "values", []), dtype=float)
        if r_arr.size and r_arr.shape == a_arr.shape:
            diff = a_arr - r_arr
            deltas[name] = {
                "shape": [int(x) for x in r_arr.shape],
                "mean_abs_diff": round(float(np.abs(diff).mean()), 6),
                "max_abs_diff": round(float(np.abs(diff).max()), 6),
                "signed_mean_diff": round(float(diff.mean()), 6),
                "l2_norm": round(float(np.linalg.norm(diff)), 6),
            }
    return deltas


def _has_cached_hf_weights() -> bool:
    hf_hub = os.path.join(os.environ.get("HF_HOME", "/cache/huggingface"), "hub")
    if not os.path.isdir(hf_hub):
        return False
    return any("alphagenome" in name.lower() for name in os.listdir(hf_hub))


def _import_dna_client_and_genome():
    from alphagenome.data import genome  # type: ignore

    try:
        from alphagenome.models.v1 import dna_client  # type: ignore
    except ImportError:
        from alphagenome.models import dna_client  # type: ignore
    return dna_client, genome


def load() -> None:
    """Download/load AlphaGenome JAX weights from Hugging Face via alphagenome_research."""
    global _MODEL
    fold = FOLD if FOLD in VALID_FOLDS else "all_folds"
    if not os.environ.get("HF_TOKEN") and not _has_cached_hf_weights():
        raise RuntimeError(
            "AlphaGenome weights on Hugging Face (google/alphagenome-all-folds) are gated. "
            "Accept the terms at https://huggingface.co/google/alphagenome-all-folds and link "
            "a Hugging Face read token in Phonos Model Library."
        )
    set_progress(phase=f"Downloading & loading AlphaGenome ({fold}) from Hugging Face…", percent=25, downloading=True)
    from alphagenome_research.model import dna_model  # type: ignore

    fasta_paths: Dict[Any, str] = {}
    hg38 = os.path.join(GENOME_DIR, "hg38.fa")
    mm10 = os.path.join(GENOME_DIR, "mm10.fa")
    try:
        dna_client, _genome = _import_dna_client_and_genome()

        if os.path.isfile(hg38):
            fasta_paths[dna_client.Organism.HOMO_SAPIENS] = hg38
        if os.path.isfile(mm10):
            fasta_paths[dna_client.Organism.MUS_MUSCULUS] = mm10
    except Exception:  # noqa: BLE001
        pass

    kwargs: Dict[str, Any] = {}
    if fasta_paths:
        kwargs["fasta_paths"] = fasta_paths
    _MODEL = dna_model.create_from_huggingface(fold, **kwargs)
    set_progress(phase="AlphaGenome ready", percent=100, downloading=False)


def _apply_strand(obj: Any, strand: str) -> Any:
    if strand in ("+", "-", ".") and hasattr(obj, "filter_to_strand"):
        try:
            return obj.filter_to_strand(strand)
        except Exception:  # noqa: BLE001
            pass
    return obj


def infer(body: Dict[str, Any]) -> Dict[str, Any]:
    if _MODEL is None:
        raise RuntimeError("AlphaGenome model is not loaded yet.")
    req = parse(body)
    dna_client, genome = _import_dna_client_and_genome()

    org_enum = getattr(dna_client.Organism, req["organism"])
    out_enums = [getattr(dna_client.OutputType, o) for o in req["requested_outputs"]]
    strand = req.get("strand", "all")
    zoom_bp = req.get("zoom_bp", 4096)
    t0 = time.monotonic()

    result: Dict[str, Any] = {
        "status": "success",
        "model": "alphagenome",
        "backend": "self_hosted_container",
        "api_version": "container",
        "fold": FOLD,
        "mode": req["prediction_mode"],
        "organism": req["organism"],
        "sequence_length": req["sequence_length"],
        "strand_filter": strand,
        "requested_outputs": req["requested_outputs"],
        "ontology_terms": req["ontology_terms"] or [],
        "links": LINKS,
    }

    mode = req["prediction_mode"]
    if mode == "sequence":
        raw_out = _apply_strand(
            _MODEL.predict_sequence(
                sequence=req["sequence"],
                organism=org_enum,
                requested_outputs=out_enums,
                ontology_terms=req["ontology_terms"],
            ),
            strand,
        )
        result["input_sequence_length"] = req["input_sequence_length"]
        result["tracks"] = _summarize_output(raw_out, req["requested_outputs"])
    elif mode == "interval":
        iv_d = req["interval"]
        iv = genome.Interval(chromosome=iv_d["chromosome"], start=iv_d["start"], end=iv_d["end"], strand=iv_d.get("strand", "."))
        try:
            raw_out = _apply_strand(
                _MODEL.predict_interval(
                    interval=iv,
                    organism=org_enum,
                    requested_outputs=out_enums,
                    ontology_terms=req["ontology_terms"],
                ),
                strand,
            )
        except Exception as exc:  # noqa: BLE001
            raise ValueError(
                f"Interval prediction on a self-hosted container requires reference FASTA (hg38.fa/mm10.fa) "
                f"mounted in {GENOME_DIR}, or use Sequence mode / the hosted Google DeepMind API. Detail: {exc}"
            ) from exc
        result["interval"] = iv_d
        result["tracks"] = _summarize_output(raw_out, req["requested_outputs"], interval_meta=iv_d)
    else:
        iv_d = req["interval"]
        v_d = req["variant"]
        iv = genome.Interval(chromosome=iv_d["chromosome"], start=iv_d["start"], end=iv_d["end"], strand=iv_d.get("strand", "."))
        var = genome.Variant(
            chromosome=v_d["chromosome"],
            position=v_d["position"],
            reference_bases=v_d["reference_bases"],
            alternate_bases=v_d["alternate_bases"],
        )
        try:
            var_out = _MODEL.predict_variant(
                interval=iv,
                variant=var,
                organism=org_enum,
                requested_outputs=out_enums,
                ontology_terms=req["ontology_terms"],
            )
        except Exception as exc:  # noqa: BLE001
            raise ValueError(
                f"Variant prediction on a self-hosted container requires reference FASTA (hg38.fa/mm10.fa) "
                f"mounted in {GENOME_DIR}, or use Sequence mode / the hosted Google DeepMind API. Detail: {exc}"
            ) from exc
        ref_out = _apply_strand(var_out.reference, strand)
        alt_out = _apply_strand(var_out.alternate, strand)
        result["interval"] = iv_d
        result["variant"] = v_d
        result["reference_tracks"] = _summarize_output(
            ref_out, req["requested_outputs"], alt_obj=alt_out, interval_meta=iv_d,
            variant_pos=v_d["position"], zoom_bp=zoom_bp, variant_obj=var,
        )
        result["alternate_tracks"] = _summarize_output(
            alt_out, req["requested_outputs"], interval_meta=iv_d, variant_pos=v_d["position"], zoom_bp=zoom_bp
        )
        result["variant_effects"] = _summarize_deltas(ref_out, alt_out, req["requested_outputs"])

    result["elapsed_seconds"] = round(time.monotonic() - t0, 3)
    return result


app = create_app("AlphaGenome", API_PATH, load, infer)
