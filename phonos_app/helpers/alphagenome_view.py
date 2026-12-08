"""Shape an AlphaGenome result JSON for the job page (templates/partials/_alphagenome_overview.html).

Handles all 6 AlphaGenome analysis modes (sequence, interval, variant, score_variant,
ism, gradients) across both the hosted Google DeepMind API (v1 & v2) and the
self-hosted Model Library container.
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional


def _num(value: Any) -> Optional[float]:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _fmt_bp(n: Optional[int]) -> str:
    if n is None:
        return "—"
    v = int(n)
    if v >= 1_000_000:
        return f"{v / 1_000_000:.2f} Mb"
    if v >= 1_000:
        return f"{v / 1_000:.1f} kb"
    return f"{v} bp"


def _fmt_interval(iv: Optional[Dict[str, Any]]) -> str:
    if not isinstance(iv, dict) or not iv.get("chromosome"):
        return ""
    s = iv.get("start")
    e = iv.get("end")
    st = iv.get("strand")
    base = f"{iv['chromosome']}:{int(s):,}-{int(e):,}" if s is not None and e is not None else str(iv["chromosome"])
    if st in ("+", "-"):
        base += f":{st}"
    return base


def _fmt_variant(v: Optional[Dict[str, Any]]) -> str:
    if not isinstance(v, dict):
        return ""
    if v.get("label"):
        return str(v["label"])
    if v.get("chromosome") and v.get("position") is not None:
        return f"{v['chromosome']}:{int(v['position']):,}:{v.get('reference_bases', '')}>{v.get('alternate_bases', '')}"
    return ""


def build_alphagenome_view(result: Optional[dict], metadata: Optional[dict] = None) -> Optional[dict]:
    """Build structured context for ``_alphagenome_overview.html`` (or None if empty)."""
    src = result if isinstance(result, dict) else None
    if not src and isinstance(metadata, dict):
        cand = metadata.get("alphagenome_output")
        if isinstance(cand, dict):
            src = cand
    if not src:
        return None

    mode = str(src.get("mode") or src.get("prediction_mode") or "sequence").lower()
    organism = str(src.get("organism") or "HOMO_SAPIENS")
    genome_build = "hg38" if organism == "HOMO_SAPIENS" else ("mm10" if organism == "MUS_MUSCULUS" else organism)
    seq_len = src.get("sequence_length")
    backend = str(src.get("backend") or "google_deepmind_api")
    api_ver = str(src.get("api_version") or ("container" if backend == "self_hosted_container" else "v1"))

    iv = src.get("interval") if isinstance(src.get("interval"), dict) else None
    var = src.get("variant") if isinstance(src.get("variant"), dict) else None
    variants = src.get("variants") if isinstance(src.get("variants"), list) else ([var] if var else [])

    # Merge legacy/current track groups
    track_groups = src.get("reference_tracks") or src.get("tracks") or {}
    alt_groups = src.get("alternate_tracks") or {}
    if not isinstance(track_groups, dict):
        track_groups = {}

    # Backfill alt_binned_profile when an older result stored ref/alt separately
    merged_groups: Dict[str, Any] = {}
    track_modalities: List[str] = []
    contact_modalities: List[str] = []
    junction_modalities: List[str] = []
    gene_expr_modalities: List[str] = []
    total_tracks = 0

    for mod, mdata in track_groups.items():
        if not isinstance(mdata, dict):
            continue
        item = dict(mdata)
        kind = item.get("kind") or (
            "junctions" if "junctions" in item else (
                "gene_expression" if "genes" in item else (
                    "contact_maps" if (mod == "CONTACT_MAPS" and item.get("tracks") and isinstance(item["tracks"][0], dict) and "matrix" in item["tracks"][0]) else "tracks"
                )
            )
        )
        item["kind"] = kind

        if kind == "tracks":
            alt_mod = alt_groups.get(mod) if isinstance(alt_groups, dict) else None
            alt_tracks = (alt_mod.get("tracks") or []) if isinstance(alt_mod, dict) else []
            tracks_copy = []
            for idx, tr in enumerate(item.get("tracks") or []):
                if not isinstance(tr, dict):
                    continue
                tc = dict(tr)
                if "alt_binned_profile" not in tc and idx < len(alt_tracks) and isinstance(alt_tracks[idx], dict):
                    alt_p = alt_tracks[idx].get("binned_profile")
                    ref_p = tc.get("binned_profile") or []
                    if alt_p and len(alt_p) == len(ref_p):
                        tc["alt_binned_profile"] = alt_p
                        tc["diff_binned_profile"] = [round(a - r, 5) for a, r in zip(alt_p, ref_p)]
                tracks_copy.append(tc)
            item["tracks"] = tracks_copy
            total_tracks += len(tracks_copy)
            track_modalities.append(mod)
        elif kind == "contact_maps":
            contact_modalities.append(mod)
        elif kind == "junctions":
            junction_modalities.append(mod)
        elif kind == "gene_expression":
            gene_expr_modalities.append(mod)
        merged_groups[mod] = item

    # Variant / interval quantitative scores
    vs_block = src.get("variant_scores") or src.get("interval_scores") or {}
    score_rows = (vs_block.get("rows") or []) if isinstance(vs_block, dict) else []
    top_quantile: Optional[float] = None
    top_score_label = ""
    if score_rows:
        best = score_rows[0]
        top_quantile = _num(best.get("quantile_score"))
        if top_quantile is None:
            top_quantile = _num(best.get("raw_score"))
        parts = [best.get("gene_name") or best.get("biosample_name") or best.get("track_name") or "", best.get("output_type") or ""]
        top_score_label = " · ".join(str(p) for p in parts if p)

    # Variant track deltas (fallback headline metric if scorers were disabled)
    variant_effects = src.get("variant_effects") if isinstance(src.get("variant_effects"), dict) else {}
    max_track_delta = 0.0
    max_delta_mod = ""
    for mod, d in variant_effects.items():
        if isinstance(d, dict):
            mv = _num(d.get("max_abs_diff")) or 0.0
            if mv > max_track_delta:
                max_track_delta = mv
                max_delta_mod = mod

    ism_data = src.get("ism") if isinstance(src.get("ism"), dict) else None
    grad_data = src.get("gradients") if isinstance(src.get("gradients"), dict) else None

    mode_titles = {
        "sequence": "DNA Sequence Prediction",
        "interval": "Genomic Interval Prediction",
        "variant": "Variant Effect Prediction & Scoring",
        "score_variant": "Quantitative Variant Scoring",
        "ism": "In Silico Mutagenesis (ISM)",
        "gradients": "Enhancer-to-Gene Input Gradients",
    }

    comparison = src.get("sequence_comparison") if isinstance(src.get("sequence_comparison"), dict) else None
    if mode == "sequence" and comparison:
        mode_titles["sequence"] = "Custom DNA: Reference vs Alternative"

    headline_parts: List[str] = []
    if comparison:
        kind = str(comparison.get("kind") or "")
        ref_len = comparison.get("reference_length")
        alt_len = comparison.get("alternate_length")
        if kind == "substitutions":
            headline_parts.append(f"{comparison.get('substitution_count', 0)} substitution(s) in {int(ref_len or 0):,} bp")
        elif kind in ("insertion", "deletion"):
            headline_parts.append(f"{kind}: {int(ref_len or 0):,} → {int(alt_len or 0):,} bp")
        else:
            headline_parts.append("REF and ALT sequences are identical")
    if var:
        headline_parts.append(_fmt_variant(var))
    elif len(variants) > 1:
        headline_parts.append(f"{len(variants)} variants")
    if src.get("gene_id"):
        headline_parts.append(str(src["gene_id"]))
    if iv:
        headline_parts.append(_fmt_interval(iv))
    elif src.get("input_sequence_length"):
        headline_parts.append(f"{int(src['input_sequence_length']):,} bp input")

    warnings: List[str] = []
    for wk in ("variant_scores_warning", "interval_scores_warning", "warning"):
        if src.get(wk):
            warnings.append(str(src[wk]))

    payload_for_js = {
        "mode": mode,
        "api_version": api_ver,
        "organism": organism,
        "genome_build": genome_build,
        "sequence_length": seq_len,
        "interval": iv,
        "variant": var,
        "variants": variants,
        "track_groups": merged_groups,
        "track_modalities": track_modalities,
        "contact_modalities": contact_modalities,
        "junction_modalities": junction_modalities,
        "gene_expr_modalities": gene_expr_modalities,
        "variant_effects": variant_effects,
        "sequence_comparison": comparison,
        "variant_scores": vs_block if isinstance(vs_block, dict) else {},
        "ism": ism_data,
        "gradients": grad_data,
    }

    return {
        "title": mode_titles.get(mode, f"AlphaGenome ({mode})"),
        "headline": " · ".join(p for p in headline_parts if p) or "Regulatory genomics prediction",
        "mode": mode,
        "backend": "Google DeepMind API" if backend == "google_deepmind_api" else "Self-hosted Container",
        "api_version": api_ver,
        "organism": organism,
        "genome_build": genome_build,
        "sequence_length": seq_len,
        "window_label": _fmt_bp(seq_len),
        "interval_label": _fmt_interval(iv),
        "variant_label": _fmt_variant(var),
        "num_variants": len(variants),
        "strand_filter": src.get("strand_filter") or "all",
        "observed_only": bool(src.get("observed_only")),
        "condition": src.get("condition") or ", ".join(src.get("ontology_terms") or []),
        "elapsed_seconds": src.get("elapsed_seconds"),
        "modalities_count": len(merged_groups),
        "total_tracks": total_tracks,
        "scores_total": vs_block.get("total_scores", len(score_rows)) if isinstance(vs_block, dict) else 0,
        "top_quantile": top_quantile,
        "top_score_label": top_score_label,
        "max_track_delta": round(max_track_delta, 4) if max_track_delta else None,
        "max_delta_mod": max_delta_mod,
        "has_tracks": bool(track_modalities),
        "has_contact_maps": bool(contact_modalities),
        "has_junctions": bool(junction_modalities),
        "has_gene_expr": bool(gene_expr_modalities),
        "has_scores": bool(score_rows),
        "has_ism": bool(ism_data and ism_data.get("matrix")),
        "has_gradients": bool(grad_data and grad_data.get("binned_saliency")),
        "warnings": warnings,
        "links": src.get("links") or {},
        "js_data": payload_for_js,
    }
