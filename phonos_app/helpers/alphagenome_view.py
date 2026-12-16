"""Shape an AlphaGenome result JSON for the job page (templates/partials/_alphagenome_overview.html).

Handles all 7 AlphaGenome analysis modes (sequence, interval, variant, score_variant,
ism, gradients, encode_cells) across Google DeepMind AlphaGenome 2 (v2), legacy API v1,
and the self-hosted Model Library container.
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Tuple

MODALITY_ACCENTS: Dict[str, str] = {
    "RNA_SEQ": "#38bdf8",
    "CAGE": "#22d3ee",
    "PROCAP": "#06b6d4",
    "DNASE": "#10b981",
    "ATAC": "#34d399",
    "SC_ATAC": "#2dd4bf",
    "METHYLATION": "#f59e0b",
    "CHIP_HISTONE": "#a78bfa",
    "CHIP_TF": "#c084fc",
    "SPLICE_SITES": "#fb7185",
    "SPLICE_SITE_USAGE": "#f43f5e",
    "SPLICE_JUNCTIONS": "#f97316",
    "CONTACT_MAPS": "#60a5fa",
    "SC_GENE_EXPRESSION": "#eab308",
    "SC_GENE_EXPRESSION_DENOISED": "#facc15",
    "POLYADENYLATION": "#e879f9",
    "CELL_EMBEDDINGS": "#818cf8",
}

ARTIFACT_LABELS: Dict[str, Tuple[str, str]] = {
    "_summary.png": ("Summary Plot", "PNG"),
    "_scores.tsv": ("Quantitative Scores", "TSV"),
    "_enhancers.bed": ("Candidate Enhancers", "BED6"),
    "_embeddings.tsv": ("Cell Embeddings", "TSV"),
    "_ism.tsv": ("ISM Matrix", "TSV"),
    "_junctions.bed": ("Splice Junctions", "BED6"),
    "_ref.bedGraph": ("Reference Signal", "bedGraph"),
    "_alt.bedGraph": ("Alternate Signal", "bedGraph"),
}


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


def _fmt_size(n: Optional[int]) -> str:
    if n is None:
        return ""
    v = float(n)
    if v >= 1024 * 1024:
        return f"{v / (1024 * 1024):.1f} MB"
    if v >= 1024:
        return f"{v / 1024:.1f} KB"
    return f"{int(v)} B"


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


def _build_external_links(
    iv: Optional[Dict[str, Any]],
    organism: str,
    gene_id: Optional[str] = None,
) -> List[Dict[str, str]]:
    links: List[Dict[str, str]] = []
    is_mouse = organism == "MUS_MUSCULUS"
    ucsc_db = "mm10" if is_mouse else "hg38"
    ens_species = "Mus_musculus" if is_mouse else "Homo_sapiens"

    if isinstance(iv, dict) and iv.get("chromosome") and iv.get("start") is not None and iv.get("end") is not None:
        chrom = str(iv["chromosome"]).strip()
        if chrom and chrom.lower() not in ("custom_dna", "custom", "sequence"):
            start = int(iv["start"])
            end = int(iv["end"])
            chrom_ucsc = chrom if chrom.lower().startswith("chr") else f"chr{chrom}"
            chrom_ens = chrom[3:] if chrom.lower().startswith("chr") else chrom
            links.append({
                "label": f"UCSC ({ucsc_db})",
                "url": f"https://genome.ucsc.edu/cgi-bin/hgTracks?db={ucsc_db}&position={chrom_ucsc}:{start}-{end}",
            })
            links.append({
                "label": "Ensembl Locus",
                "url": f"https://www.ensembl.org/{ens_species}/Location/View?r={chrom_ens}:{start}-{end}",
            })
    if gene_id:
        gid = str(gene_id).strip().split(".")[0]
        if gid.upper().startswith(("ENSG", "ENSMUSG")):
            links.append({
                "label": f"Ensembl {gid}",
                "url": f"https://www.ensembl.org/{ens_species}/Gene/Summary?g={gid}",
            })
    return links


def _build_python_snippet(
    *,
    api_ver: str,
    model_version: str,
    mode: str,
    organism: str,
    conditions: List[str],
    iv: Optional[Dict[str, Any]],
    var: Optional[Dict[str, Any]],
    gene_id: Optional[str],
    requested_outputs: List[str],
    seq_len: Optional[int],
    has_cell_cond: bool,
) -> str:
    """Generate a reproducible AlphaGenome Python SDK snippet matching this job."""
    cond_val = conditions[0] if conditions else ("UBERON:0002107" if organism == "MUS_MUSCULUS" else "EFO:0002067")
    outs_list = requested_outputs or ["RNA_SEQ", "DNASE", "ATAC", "CAGE", "METHYLATION"]
    outs_expr = ", ".join(f"dna_client.OutputType.{o}" for o in outs_list[:8])
    org_expr = f"dna_client.Organism.{organism}" if organism in ("HOMO_SAPIENS", "MUS_MUSCULUS") else "dna_client.Organism.HOMO_SAPIENS"

    if api_ver == "v1":
        lines = [
            "import os",
            "from alphagenome.data import genome",
            "from alphagenome.models import dna_client",
            "",
            'client = dna_client.create(os.environ["ALPHAGENOME_API_KEY"])',
        ]
        if mode == "variant" and var and iv:
            lines += [
                f'interval = genome.Interval("{iv["chromosome"]}", {iv["start"]}, {iv["end"]})',
                f'variant = genome.Variant("{var["chromosome"]}", {var["position"]}, "{var.get("reference_bases", "A")}", "{var.get("alternate_bases", "C")}")',
                f"out = client.predict_variant(interval=interval, variant=variant, requested_outputs=[{outs_expr}], ontology_terms={conditions!r})",
            ]
        elif iv:
            lines += [
                f'interval = genome.Interval("{iv["chromosome"]}", {iv["start"]}, {iv["end"]})',
                f"out = client.predict_interval(interval=interval, requested_outputs=[{outs_expr}], ontology_terms={conditions!r})",
            ]
        else:
            lines.append(f'out = client.predict_sequence(sequence=dna_seq, requested_outputs=[{outs_expr}], ontology_terms={conditions!r})')
        return "\n".join(lines)

    # AlphaGenome 2 (v2)
    mv = model_version or "ALL_FOLDS"
    lines = [
        "import os",
        "from alphagenome.data import genome",
        "from alphagenome.models.v2 import dna_client, variant_scorers",
        "",
        f'client = dna_client.create(os.environ["ALPHAGENOME_API_KEY"], model_version=dna_client.ModelVersion.{mv})',
    ]
    cond_arg = "cell_conditioning=adata" if has_cell_cond else f'condition="{cond_val}"'

    if mode == "encode_cells":
        lines += [
            "import anndata as ad",
            'adata = ad.read_h5ad("cells.h5ad")  # raw UMI counts, var_names = Ensembl gene IDs',
            f"embeddings = client.encode_cells(adata, organism={org_expr})",
            "print(embeddings.shape)",
        ]
    elif mode == "gradients":
        gid = gene_id or "ENSG00000141510"
        lines += [
            f"grad = client.predict_interval_gradients(",
            f'    gene_id="{gid}",',
            f"    {cond_arg},",
            f"    organism={org_expr},",
            f"    requested_output=dna_client.OutputType.{(outs_list[0] if outs_list else 'RNA_SEQ')},",
            f"    sequence_length={int(seq_len or 1048576)},",
            ")",
        ]
    elif mode == "ism" and iv:
        lines += [
            f'interval = genome.Interval("{iv["chromosome"]}", {iv["start"]}, {iv["end"]})',
            f"scores = client.score_ism_variants(",
            f"    interval=interval, ism_interval=ism_interval, {cond_arg},",
            f"    variant_scorers=[variant_scorers.RECOMMENDED_VARIANT_SCORERS['DNASE']],",
            f"    organism={org_expr},",
            ")",
        ]
    elif mode in ("variant", "score_variant") and var and iv:
        lines += [
            f'interval = genome.Interval("{iv["chromosome"]}", {iv["start"]}, {iv["end"]})',
            f'variant = genome.Variant("{var["chromosome"]}", {var["position"]}, "{var.get("reference_bases", "A")}", "{var.get("alternate_bases", "C")}")',
        ]
        if mode == "variant":
            lines += [
                "pred = client.predict_variant(",
                f"    interval=interval, variant=variant, {cond_arg},",
                f"    requested_outputs=[{outs_expr}],",
                f"    organism={org_expr},",
                ")",
            ]
        lines += [
            "scores = client.score_variant(",
            f"    interval=interval, variant=variant, {cond_arg},",
            f"    variant_scorers=variant_scorers.get_recommended_scorers({org_expr}),",
            f"    organism={org_expr},",
            ")",
            "df = variant_scorers.tidy_scores(scores)",
        ]
    elif iv and str(iv.get("chromosome", "")).lower() not in ("custom_dna", "custom", ""):
        lines += [
            f'interval = genome.Interval("{iv["chromosome"]}", {iv["start"]}, {iv["end"]})',
            "pred = client.predict_interval(",
            f"    interval=interval, {cond_arg},",
            f"    requested_outputs=[{outs_expr}],",
            f"    organism={org_expr},",
            ")",
        ]
    else:
        lines += [
            "pred = client.predict_sequence(",
            f"    sequence=dna_seq, {cond_arg},",
            f"    requested_outputs=[{outs_expr}],",
            f"    organism={org_expr},",
            ")",
        ]
    return "\n".join(lines)


def _compute_imputation_summary(
    src: Dict[str, Any],
    merged_groups: Dict[str, Any],
    score_rows: List[Dict[str, Any]],
) -> Dict[str, int]:
    raw = src.get("imputation_summary")
    if isinstance(raw, dict) and sum(int(raw.get(k) or 0) for k in ("observed", "imputed_supported", "imputed_exploratory")) > 0:
        return {
            "observed": int(raw.get("observed") or 0),
            "imputed_supported": int(raw.get("imputed_supported") or 0),
            "imputed_exploratory": int(raw.get("imputed_exploratory") or 0),
        }
    counts = {"observed": 0, "imputed_supported": 0, "imputed_exploratory": 0}
    for mdata in merged_groups.values():
        if not isinstance(mdata, dict):
            continue
        for item in (mdata.get("tracks") or []) + (mdata.get("junctions") or []):
            if isinstance(item, dict):
                im = str(item.get("imputation_mode") or "").strip().lower()
                if im in counts:
                    counts[im] += 1
    if sum(counts.values()) == 0:
        for row in score_rows:
            if isinstance(row, dict):
                im = str(row.get("imputation_mode") or "").strip().lower()
                if im in counts:
                    counts[im] += 1
    return counts


def _build_artifacts_list(metadata: Optional[dict], job_id: Optional[str]) -> List[Dict[str, str]]:
    if not job_id:
        return []
    out: List[Dict[str, str]] = []
    seen: set[str] = set()
    arts = (metadata.get("artifacts_info") or []) if isinstance(metadata, dict) else []
    for a in arts:
        if not isinstance(a, dict) or not a.get("filename"):
            continue
        fname = str(a["filename"])
        if fname in seen:
            continue
        seen.add(fname)
        label = fname
        badge = fname.rsplit(".", 1)[-1].upper() if "." in fname else "FILE"
        for suffix, (lbl, bdg) in ARTIFACT_LABELS.items():
            if fname.endswith(suffix):
                label, badge = lbl, bdg
                break
        out.append({
            "filename": fname,
            "label": label,
            "badge": badge,
            "size": _fmt_size(a.get("size_bytes")),
            "url": f"/download_job_artifact/{job_id}/{fname}",
        })
    out.append({
        "filename": f"alphagenome_{str(job_id)[:8]}.json",
        "label": "Full JSON",
        "badge": "JSON",
        "size": "",
        "url": f"/download_output/{job_id}",
    })
    return out


def build_alphagenome_view(
    result: Optional[dict],
    metadata: Optional[dict] = None,
    job_id: Optional[str] = None,
) -> Optional[dict]:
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

    raw_api_ver = str(src.get("api_version") or "").strip().lower()
    if raw_api_ver:
        api_ver = raw_api_ver
    elif backend == "self_hosted_container":
        api_ver = "container"
    elif any(k in src for k in ("model_version", "imputation_summary", "cell_embeddings", "gradients", "conditions")):
        api_ver = "v2"
    else:
        api_ver = "v1"

    model_family = (
        "AlphaGenome 2" if api_ver == "v2"
        else ("AlphaGenome (Self-hosted)" if api_ver == "container" else "AlphaGenome 1")
    )
    model_version = str(src.get("model_version") or ("ALL_FOLDS" if api_ver == "v2" else ""))

    iv = src.get("interval") if isinstance(src.get("interval"), dict) else None
    var = src.get("variant") if isinstance(src.get("variant"), dict) else None
    variants = src.get("variants") if isinstance(src.get("variants"), list) else ([var] if var else [])

    # Normalize conditions list
    conditions: List[str] = []
    raw_conds = src.get("conditions")
    if isinstance(raw_conds, list):
        conditions = [str(c).strip() for c in raw_conds if str(c).strip()]
    elif src.get("condition"):
        conditions = [c.strip() for c in str(src["condition"]).split(",") if c.strip()]
    elif isinstance(src.get("ontology_terms"), list):
        conditions = [str(c).strip() for c in src["ontology_terms"] if str(c).strip()]
    default_condition_applied = bool(src.get("default_condition_applied"))
    cell_conditioning = src.get("cell_conditioning") if isinstance(src.get("cell_conditioning"), dict) else None

    # Merge legacy/current track groups
    track_groups = src.get("reference_tracks") or src.get("tracks") or {}
    alt_groups = src.get("alternate_tracks") or {}
    if not isinstance(track_groups, dict):
        track_groups = {}

    merged_groups: Dict[str, Any] = {}
    track_modalities: List[str] = []
    contact_modalities: List[str] = []
    junction_modalities: List[str] = []
    gene_expr_modalities: List[str] = []
    total_tracks = 0
    cell_embeddings = src.get("cell_embeddings") if isinstance(src.get("cell_embeddings"), dict) else None

    for mod, mdata in track_groups.items():
        if not isinstance(mdata, dict):
            continue
        item = dict(mdata)
        kind = item.get("kind") or (
            "cell_embeddings" if (mod == "CELL_EMBEDDINGS" or "cells" in item) else (
                "junctions" if "junctions" in item else (
                    "gene_expression" if "genes" in item else (
                        "contact_maps" if (mod == "CONTACT_MAPS" and item.get("tracks") and isinstance(item["tracks"][0], dict) and "matrix" in item["tracks"][0]) else "tracks"
                    )
                )
            )
        )
        item["kind"] = kind

        if kind == "cell_embeddings":
            if cell_embeddings is None:
                cell_embeddings = item
            merged_groups[mod] = item
            continue

        if kind == "tracks":
            alt_mod = alt_groups.get(mod) if isinstance(alt_groups, dict) else None
            alt_tracks = (alt_mod.get("tracks") or []) if isinstance(alt_mod, dict) else []
            tracks_copy = []
            for idx, tr in enumerate(item.get("tracks") or []):
                if not isinstance(tr, dict):
                    continue
                tc = dict(tr)
                if "biosample_curie" not in tc and tc.get("ontology_curie"):
                    tc["biosample_curie"] = tc["ontology_curie"]
                elif "ontology_curie" not in tc and tc.get("biosample_curie"):
                    tc["ontology_curie"] = tc["biosample_curie"]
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
    score_rows: List[Dict[str, Any]] = []
    if isinstance(vs_block, dict):
        for r in (vs_block.get("rows") or []):
            if not isinstance(r, dict):
                continue
            rc = dict(r)
            if not rc.get("biosample_curie") and rc.get("ontology_curie"):
                rc["biosample_curie"] = rc["ontology_curie"]
            elif not rc.get("ontology_curie") and rc.get("biosample_curie"):
                rc["ontology_curie"] = rc["biosample_curie"]
            if not rc.get("target_label"):
                if rc.get("gene_name"):
                    rc["target_label"] = str(rc["gene_name"])
                elif rc.get("cpg_position") is not None:
                    try:
                        cpg_int = int(round(float(rc["cpg_position"])))
                        rc["cpg_position"] = cpg_int
                        rc["target_label"] = f"CpG:{cpg_int}"
                    except (TypeError, ValueError):
                        rc["target_label"] = f"CpG:{rc['cpg_position']}"
                elif rc.get("gene_id"):
                    rc["target_label"] = str(rc["gene_id"])
            score_rows.append(rc)

    has_quantiles = bool(
        (vs_block.get("has_quantiles") if isinstance(vs_block, dict) and "has_quantiles" in vs_block else False)
        or any(_num(r.get("quantile_score")) is not None for r in score_rows)
    )
    vs_enriched = dict(vs_block) if isinstance(vs_block, dict) else {}
    vs_enriched["rows"] = score_rows
    vs_enriched["has_quantiles"] = has_quantiles

    top_score_val: Optional[float] = None
    top_score_kind = "quantile" if has_quantiles else "raw"
    top_score_label = ""
    if score_rows:
        best = score_rows[0]
        top_score_val = _num(best.get("quantile_score")) if has_quantiles else _num(best.get("raw_score"))
        if top_score_val is None:
            top_score_val = _num(best.get("raw_score"))
        parts = [
            best.get("target_label") or best.get("gene_name") or best.get("biosample_name") or best.get("track_name") or "",
            best.get("output_type") or "",
        ]
        top_score_label = " · ".join(str(p) for p in parts if p)

    # Variant track deltas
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
    grad_batch = src.get("gradients_batch") if isinstance(src.get("gradients_batch"), list) else None
    comparison = src.get("sequence_comparison") if isinstance(src.get("sequence_comparison"), dict) else None

    # Imputation provenance breakdown
    imputation_summary = _compute_imputation_summary(src, merged_groups, score_rows)
    imputation_total = sum(imputation_summary.values())
    imputation_pct = {
        "observed": round(100.0 * imputation_summary["observed"] / imputation_total, 1) if imputation_total else 0.0,
        "imputed_supported": round(100.0 * imputation_summary["imputed_supported"] / imputation_total, 1) if imputation_total else 0.0,
        "imputed_exploratory": round(100.0 * imputation_summary["imputed_exploratory"] / imputation_total, 1) if imputation_total else 0.0,
    }

    # Modality summary cards
    score_by_mod = (vs_block.get("by_modality") or {}) if isinstance(vs_block, dict) else {}
    modality_cards: List[Dict[str, Any]] = []
    seen_mods: set[str] = set()
    for mod, mdata in merged_groups.items():
        if not isinstance(mdata, dict):
            continue
        seen_mods.add(mod)
        kind = mdata.get("kind", "tracks")
        tr_list = mdata.get("tracks") or []
        max_sig = None
        max_diff = _num((variant_effects.get(mod) or {}).get("max_abs_diff"))
        signed_diff = _num((variant_effects.get(mod) or {}).get("signed_mean_diff"))
        obs_cnt = 0
        if kind == "tracks" and tr_list:
            maxes = [_num(t.get("max")) for t in tr_list if isinstance(t, dict)]
            maxes = [x for x in maxes if x is not None]
            if maxes:
                max_sig = round(max(maxes), 4)
            if max_diff is None:
                diffs = [_num(t.get("max_abs_diff")) for t in tr_list if isinstance(t, dict)]
                diffs = [x for x in diffs if x is not None]
                if diffs:
                    max_diff = round(max(diffs), 4)
            obs_cnt = sum(1 for t in tr_list if isinstance(t, dict) and str(t.get("imputation_mode") or "").lower() == "observed")
            count = len(tr_list)
            jump = "#agv-sec-tracks"
        elif kind == "contact_maps":
            count = len(tr_list)
            obs_cnt = sum(1 for t in tr_list if isinstance(t, dict) and str(t.get("imputation_mode") or "").lower() == "observed")
            jump = "#agv-sec-contacts"
        elif kind == "junctions":
            count = len(mdata.get("junctions") or [])
            jump = "#agv-sec-splicing"
        elif kind == "gene_expression":
            count = int(mdata.get("num_genes") or len(mdata.get("genes") or []))
            jump = "#agv-sec-sc"
        elif kind == "cell_embeddings":
            count = int(mdata.get("num_cells") or 0)
            jump = "#agv-sec-embeddings"
        else:
            count = len(tr_list)
            jump = "#agv-sec-tracks"

        s_info = score_by_mod.get(mod) if isinstance(score_by_mod, dict) else None
        top_sc = None
        sc_cnt = 0
        if isinstance(s_info, dict):
            sc_cnt = int(s_info.get("count") or 0)
            q_cand = _num(s_info.get("top_quantile"))
            if q_cand is None:
                q_cand = _num(s_info.get("max_quantile"))
            r_cand = _num(s_info.get("top_raw"))
            if r_cand is None:
                r_cand = _num(s_info.get("max_raw"))
            top_sc = q_cand if (has_quantiles and q_cand is not None) else r_cand

        modality_cards.append({
            "name": mod,
            "kind": kind,
            "accent": MODALITY_ACCENTS.get(mod, "#38bdf8"),
            "count": count,
            "resolution": mdata.get("resolution"),
            "max_signal": max_sig,
            "max_abs_diff": round(max_diff, 4) if max_diff is not None else None,
            "signed_mean_diff": round(signed_diff, 4) if signed_diff is not None else None,
            "score_count": sc_cnt,
            "top_score": round(top_sc, 4) if top_sc is not None else None,
            "observed_count": obs_cnt,
            "jump": jump,
        })

    # Add score-only modalities (e.g. score_variant mode or POLYADENYLATION derived paQTL)
    if isinstance(score_by_mod, dict):
        for mod, s_info in score_by_mod.items():
            if mod in seen_mods or not isinstance(s_info, dict):
                continue
            q_cand = _num(s_info.get("top_quantile"))
            if q_cand is None:
                q_cand = _num(s_info.get("max_quantile"))
            r_cand = _num(s_info.get("top_raw"))
            if r_cand is None:
                r_cand = _num(s_info.get("max_raw"))
            top_sc = q_cand if (has_quantiles and q_cand is not None) else r_cand
            modality_cards.append({
                "name": mod,
                "kind": "scores",
                "accent": MODALITY_ACCENTS.get(mod, "#38bdf8"),
                "count": int(s_info.get("count") or 0),
                "resolution": None,
                "max_signal": None,
                "max_abs_diff": None,
                "signed_mean_diff": None,
                "score_count": int(s_info.get("count") or 0),
                "top_score": round(top_sc, 4) if top_sc is not None else None,
                "observed_count": 0,
                "jump": "#agv-sec-scores",
            })

    # Automated biological executive summary
    insights: List[Dict[str, str]] = []
    if score_rows:
        best = score_rows[0]
        target = best.get("target_label") or best.get("gene_name") or best.get("biosample_name") or best.get("track_name") or "top track"
        b_mod = best.get("output_type") or best.get("variant_scorer") or "modality"
        b_val = _num(best.get("quantile_score")) if has_quantiles else _num(best.get("raw_score"))
        if b_val is None:
            b_val = _num(best.get("raw_score")) or 0.0
        direction = "gain / increase" if b_val >= 0 else "loss / decrease"
        score_label = "quantile" if has_quantiles else "raw score"
        biosample = best.get("biosample_name") or best.get("biosample_curie") or ""
        bs_suffix = f" in {biosample}" if biosample else ""
        insights.append({
            "tone": "pos" if b_val >= 0 else "neg",
            "title": "Strongest predicted regulatory effect",
            "text": f"{target} ({b_mod}{bs_suffix}): {b_val:+.4f} {score_label} ({direction}).",
        })
        if api_ver == "v2" and not has_quantiles:
            insights.append({
                "tone": "info",
                "title": "AlphaGenome 2 scoring scale",
                "text": "AlphaGenome 2 reports uncalibrated raw variant effect scores across biosample conditions (gnomAD quantile layers were retired in v2).",
            })
    if max_track_delta > 0 and max_delta_mod:
        sdiff = _num((variant_effects.get(max_delta_mod) or {}).get("signed_mean_diff"))
        dir_txt = ""
        if sdiff is not None and abs(sdiff) > 1e-6:
            dir_txt = " (net Alt gain)" if sdiff > 0 else " (net Alt loss)"
        insights.append({
            "tone": "accent",
            "title": "Peak track perturbation",
            "text": f"{max_delta_mod} shows the largest Reference vs Alternate signal shift (max |Δ| = {max_track_delta:.4f}){dir_txt}.",
        })
    if comparison and comparison.get("kind"):
        ck = str(comparison["kind"])
        if ck == "substitutions":
            insights.append({
                "tone": "info",
                "title": "Sequence comparison",
                "text": f"Comparing {comparison.get('substitution_count', 0)} base substitution(s) across {int(comparison.get('reference_length') or 0):,} bp custom DNA.",
            })
        elif ck in ("insertion", "deletion"):
            insights.append({
                "tone": "info",
                "title": "Sequence comparison",
                "text": f"Comparing {ck}: Reference {int(comparison.get('reference_length') or 0):,} bp vs Alternate {int(comparison.get('alternate_length') or 0):,} bp.",
            })
    if grad_data and grad_data.get("binned_saliency"):
        tg = grad_data.get("target_gene") or {}
        gname = tg.get("gene_name") or tg.get("name") or tg.get("gene_id") or src.get("gene_id") or "target gene"
        n_called = int(grad_data.get("enhancers_above_threshold") or 0)
        thr = grad_data.get("calibrated_threshold")
        peaks = grad_data.get("top_enhancer_peaks") or []
        top_pk = peaks[0] if peaks else None
        if top_pk:
            dist_kb = round((top_pk.get("distance_to_tss_bp") or 0) / 1000.0, 1)
            dir_lbl = top_pk.get("direction") or "activating"
            thr_txt = f" ({n_called} above calibrated {thr} threshold)" if thr else ""
            insights.append({
                "tone": "pos" if dir_lbl == "activating" else "neg",
                "title": "Enhancer-to-Gene attribution",
                "text": f"{gname} ({grad_data.get('output_type', 'RNA_SEQ')}): strongest candidate element at {dist_kb:+.1f} kb from TSS ({dir_lbl}, score {top_pk.get('saliency')}){thr_txt}.",
            })
    if ism_data and ism_data.get("top_mutations"):
        m0 = ism_data["top_mutations"][0]
        insights.append({
            "tone": "pos" if (m0.get("score") or 0) >= 0 else "neg",
            "title": "Peak ISM motif sensitivity",
            "text": f"{m0.get('chromosome')}:{int(m0.get('position') or 0):,} {m0.get('reference_bases')}→{m0.get('alternate_bases')} yields ISM score {float(m0.get('score') or 0):+.4f} ({ism_data.get('scorer', 'DNASE')}).",
        })
    if cell_embeddings and cell_embeddings.get("num_cells"):
        nc = int(cell_embeddings["num_cells"])
        ld = int(cell_embeddings.get("latent_dim") or 0)
        p1 = cell_embeddings.get("variance_explained_pc1") or 0
        p2 = cell_embeddings.get("variance_explained_pc2") or 0
        cos = cell_embeddings.get("mean_pairwise_cosine")
        cos_txt = f"; mean pairwise cosine = {cos:.3f}" if cos is not None else ""
        insights.append({
            "tone": "accent",
            "title": "Single-cell latent space",
            "text": f"Encoded {nc} cells into {ld}D AlphaGenome 2 embeddings (PC1+PC2 capture {p1 + p2:.1f}% variance{cos_txt}).",
        })
    if imputation_total > 0:
        insights.append({
            "tone": "info",
            "title": "Data provenance",
            "text": (
                f"{imputation_summary['observed']} of {imputation_total} tracks ({imputation_pct['observed']:.0f}%) "
                f"are experimentally observed; {imputation_summary['imputed_supported']} imputed-supported, "
                f"{imputation_summary['imputed_exploratory']} imputed-exploratory."
            ),
        })

    mode_titles = {
        "sequence": "DNA Sequence Prediction",
        "interval": "Genomic Interval Prediction",
        "variant": "Variant Effect Prediction & Scoring",
        "score_variant": "Quantitative Variant Scoring",
        "ism": "In Silico Mutagenesis (ISM)",
        "gradients": "Enhancer-to-Gene Input Gradients",
        "encode_cells": "Single-Cell Autoencoder Embeddings",
    }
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
    elif cell_embeddings and cell_embeddings.get("num_cells"):
        headline_parts.append(f"{int(cell_embeddings['num_cells'])} cells · {int(cell_embeddings.get('latent_dim') or 0)}D")
    elif src.get("input_sequence_length"):
        headline_parts.append(f"{int(src['input_sequence_length']):,} bp input")

    warnings: List[str] = []
    for wk in ("variant_scores_warning", "interval_scores_warning", "warning"):
        if src.get(wk):
            warnings.append(str(src[wk]))

    has_tracks = bool(track_modalities)
    has_contact_maps = bool(contact_modalities)
    has_junctions = bool(junction_modalities)
    has_gene_expr = bool(gene_expr_modalities)
    has_scores = bool(score_rows)
    has_ism = bool(ism_data and ism_data.get("matrix"))
    has_gradients = bool(grad_data and grad_data.get("binned_saliency"))
    has_cell_embeddings = bool(cell_embeddings and (cell_embeddings.get("cells") or cell_embeddings.get("num_cells")))

    sections: List[Dict[str, Any]] = []
    if insights or modality_cards or imputation_total or comparison:
        sections.append({"id": "agv-sec-summary", "label": "Overview", "count": len(modality_cards) or None})
    if has_tracks:
        sections.append({"id": "agv-sec-tracks", "label": "Genome Browser", "count": total_tracks})
    if has_scores:
        sections.append({"id": "agv-sec-scores", "label": "Scores", "count": vs_enriched.get("total_scores", len(score_rows))})
    if has_contact_maps:
        sections.append({"id": "agv-sec-contacts", "label": "3D Contacts", "count": len((merged_groups.get(contact_modalities[0]) or {}).get("tracks") or [])})
    if has_junctions:
        sections.append({"id": "agv-sec-splicing", "label": "Splicing", "count": len((merged_groups.get(junction_modalities[0]) or {}).get("junctions") or [])})
    if has_ism:
        sections.append({"id": "agv-sec-ism", "label": "ISM Logo", "count": ism_data.get("num_variants_scored") if ism_data else None})
    if has_gradients:
        sections.append({"id": "agv-sec-gradients", "label": "E2G Gradients", "count": len((grad_data or {}).get("top_enhancer_peaks") or [])})
    if has_gene_expr:
        sections.append({"id": "agv-sec-sc", "label": "Single-Cell CPM", "count": len((merged_groups.get(gene_expr_modalities[0]) or {}).get("genes") or [])})
    if has_cell_embeddings:
        sections.append({"id": "agv-sec-embeddings", "label": "Cell Embeddings", "count": int((cell_embeddings or {}).get("num_cells") or 0)})

    external_links = _build_external_links(iv, organism, src.get("gene_id"))
    artifacts = _build_artifacts_list(metadata, job_id)
    python_snippet = _build_python_snippet(
        api_ver=api_ver,
        model_version=model_version,
        mode=mode,
        organism=organism,
        conditions=conditions,
        iv=iv,
        var=var,
        gene_id=src.get("gene_id"),
        requested_outputs=list(src.get("requested_outputs") or track_modalities),
        seq_len=seq_len,
        has_cell_cond=bool(cell_conditioning),
    )

    payload_for_js = {
        "mode": mode,
        "api_version": api_ver,
        "model_family": model_family,
        "model_version": model_version,
        "organism": organism,
        "genome_build": genome_build,
        "sequence_length": seq_len,
        "conditions": conditions,
        "cell_conditioning": cell_conditioning,
        "interval": iv,
        "variant": var,
        "variants": variants,
        "track_groups": merged_groups,
        "track_modalities": track_modalities,
        "contact_modalities": contact_modalities,
        "junction_modalities": junction_modalities,
        "gene_expr_modalities": gene_expr_modalities,
        "modality_accents": MODALITY_ACCENTS,
        "modality_cards": modality_cards,
        "imputation_summary": imputation_summary,
        "variant_effects": variant_effects,
        "sequence_comparison": comparison,
        "variant_scores": vs_enriched,
        "has_quantiles": has_quantiles,
        "ism": ism_data,
        "gradients": grad_data,
        "gradients_batch": grad_batch,
        "cell_embeddings": cell_embeddings,
        "python_snippet": python_snippet,
    }

    return {
        "title": mode_titles.get(mode, f"AlphaGenome ({mode})"),
        "headline": " · ".join(p for p in headline_parts if p) or "Regulatory genomics prediction",
        "mode": mode,
        "backend": "Google DeepMind API" if backend == "google_deepmind_api" else "Self-hosted Container",
        "model_family": model_family,
        "api_version": api_ver,
        "model_version": model_version,
        "organism": organism,
        "genome_build": genome_build,
        "sequence_length": seq_len,
        "window_label": _fmt_bp(seq_len),
        "interval_label": _fmt_interval(iv),
        "variant_label": _fmt_variant(var),
        "num_variants": len(variants),
        "strand_filter": src.get("strand_filter") or "all",
        "observed_only": bool(src.get("observed_only")),
        "condition": ", ".join(conditions),
        "conditions": conditions,
        "default_condition_applied": default_condition_applied,
        "cell_conditioning": cell_conditioning,
        "elapsed_seconds": src.get("elapsed_seconds"),
        "modalities_count": len(modality_cards) or len(merged_groups),
        "total_tracks": total_tracks,
        "scores_total": vs_enriched.get("total_scores", len(score_rows)),
        "has_quantiles": has_quantiles,
        "top_quantile": top_score_val,  # backward-compatible alias
        "top_score_val": top_score_val,
        "top_score_kind": top_score_kind,
        "top_score_label": top_score_label,
        "max_track_delta": round(max_track_delta, 4) if max_track_delta else None,
        "max_delta_mod": max_delta_mod,
        "enhancers_called": int(grad_data.get("enhancers_above_threshold") or 0) if grad_data else 0,
        "grad_target_gene": (grad_data.get("target_gene") or {}) if grad_data else {},
        "grad_scalar_score": grad_data.get("scalar_score") if grad_data else None,
        "grad_threshold": grad_data.get("calibrated_threshold") if grad_data else None,
        "grad_output_type": grad_data.get("output_type") if grad_data else None,
        "grad_biosample": grad_data.get("biosample_name") if grad_data else "",
        "cells_encoded": int(cell_embeddings.get("num_cells") or 0) if cell_embeddings else 0,
        "latent_dim": int(cell_embeddings.get("latent_dim") or 0) if cell_embeddings else 0,
        "cell_pca_var": (
            round(float(cell_embeddings.get("variance_explained_pc1") or 0) + float(cell_embeddings.get("variance_explained_pc2") or 0), 1)
            if cell_embeddings else None
        ),
        "cell_mean_cosine": cell_embeddings.get("mean_pairwise_cosine") if cell_embeddings else None,
        "imputation_summary": imputation_summary,
        "imputation_total": imputation_total,
        "imputation_pct": imputation_pct,
        "modality_cards": modality_cards,
        "insights": insights,
        "sequence_comparison": comparison,
        "sections": sections,
        "external_links": external_links,
        "artifacts": artifacts,
        "python_snippet": python_snippet,
        "has_tracks": has_tracks,
        "has_contact_maps": has_contact_maps,
        "has_junctions": has_junctions,
        "has_gene_expr": has_gene_expr,
        "has_scores": has_scores,
        "has_ism": has_ism,
        "has_gradients": has_gradients,
        "has_cell_embeddings": has_cell_embeddings,
        "warnings": warnings,
        "links": src.get("links") or {},
        "js_data": payload_for_js,
    }
