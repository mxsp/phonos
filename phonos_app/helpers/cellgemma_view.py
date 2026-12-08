"""Shape a CellGemma result for the job page (templates/partials/_cellgemma_overview.html).

Reads both result files Phonos writes for CellGemma: the classic job's (``production/cellgemma_worker.py``,
the Studio relay's answer with ``all_genes``) and the CellGemma Live add-on's saved result (``genes``).
"""
from __future__ import annotations

import math
from typing import Any, Optional

TABLE_LIMIT = 600


def _num(value: Any) -> Optional[float]:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _row(raw: dict) -> dict:
    lfc = _num(raw.get("lfc", raw.get("log_fold_change", raw.get("predicted_lfc")))) or 0.0
    control = _num(raw.get("control", raw.get("baseline", raw.get("control_expr"))))
    mean_base = _num(raw.get("mean_baseline", raw.get("global_mean", raw.get("baseline_expr"))))
    mean_shift = _num(raw.get("mean_shift"))
    if mean_shift is None and control is not None and mean_base is not None:
        mean_shift = mean_base - control
    pct = _num(raw.get("pct_change", raw.get("pct_shift")))
    if pct is None:
        pct = (math.exp(max(-50.0, min(50.0, lfc))) - 1) * 100
    return {
        "gene": str(raw.get("gene") or ""),
        "direction": raw.get("direction") or ("up" if lfc >= 0 else "down"),
        "rank": raw.get("rank", raw.get("residual_rank")),
        "control": control,
        "mean_baseline": mean_base,
        "mean_shift": mean_shift,
        "residual": _num(raw.get("residual", raw.get("residual_delta"))),
        "predicted": _num(raw.get("predicted", raw.get("predicted_expr"))),
        "lfc": lfc,
        "pct_change": pct,
    }


def build_cellgemma_view(result: Optional[dict], metadata: Optional[dict] = None) -> Optional[dict]:
    """The page's data, or None when there is nothing to show."""
    meta_out = (metadata or {}).get("cellgemma_output") if isinstance(metadata, dict) else None
    src = result if isinstance(result, dict) else (meta_out if isinstance(meta_out, dict) else None)
    if not src:
        return None
    raw_rows = src.get("all_genes") or src.get("genes") or src.get("changes") or []
    rows = [_row(r) for r in raw_rows if isinstance(r, dict) and r.get("gene")]
    if not rows:  # metadata only (output file gone): the saved top genes
        rows = [_row(r) for r in (src.get("top_up") or []) + (src.get("top_down") or []) if isinstance(r, dict)]
    up = sorted((r for r in rows if r["direction"] == "up"), key=lambda r: -r["lfc"])
    down = sorted((r for r in rows if r["direction"] == "down"), key=lambda r: r["lfc"])
    by_rank = sorted(rows, key=lambda r: (r["direction"] != "up", r["rank"] if isinstance(r["rank"], int) else 10 ** 6))
    max_abs = max([abs(r["lfc"]) for r in rows] + [0.01])
    req = src.get("request") or src.get("container_request") or {}
    cell = src.get("cell") or {}
    if cell.get("source") == "user":
        cell_text = "Your baseline profile" + (f" ({cell.get('matched_genes')} genes matched)" if cell.get("matched_genes") else "")
    elif cell:
        cell_text = " · ".join(str(x) for x in (cell.get("cell_line"), f"control cell #{cell.get('cell_index', 0)}",
                                                cell.get("cell_id")) if x not in (None, ""))
    else:
        cell_text = ""
    warnings = list(src.get("warnings") or [])
    if src.get("note"):
        warnings.append(src["note"])
    return {
        "label": src.get("label") or req.get("drug_name") or req.get("gene") or "CellGemma prediction",
        "headline": src.get("headline") or src.get("verdict") or "",
        "dataset": src.get("dataset") or req.get("dataset") or "",
        "kind": req.get("perturbation_type") or src.get("perturbation_type") or "",
        "cell_text": cell_text,
        "count_up": src.get("count_up", src.get("n_upregulated", len(up))),
        "count_down": src.get("count_down", src.get("n_downregulated", len(down))),
        "expressed_genes": src.get("expressed_genes"),
        "prompt_genes": src.get("prompt_genes"),
        "truncated": bool(src.get("truncated")),
        "generated_tokens": src.get("generated_tokens"),
        "max_new_tokens": src.get("max_new_tokens") or req.get("max_new_tokens"),
        "temperature": src.get("temperature", req.get("temperature")),
        "seed": src.get("seed", req.get("seed")),
        "decoded": bool(src.get("decoded", True)),
        "warnings": warnings,
        "top_up": up[:12],
        "top_down": down[:12],
        "genes": by_rank[:TABLE_LIMIT],
        "gene_total": len(rows),
        "max_abs": max_abs,
        "perturbation_text": src.get("perturbation_text") or "",
        "prompt": src.get("prompt") or src.get("prompt_preview") or "",
        "raw_output": src.get("raw_output") or src.get("raw_output_text") or src.get("raw_response") or "",
    }
