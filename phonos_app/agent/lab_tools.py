"""Pandora science/platform tools that produce artifacts or enrich the graph.

* ``cellgemma_predict`` runs one prediction on the self-hosted CellGemma
  container through the same relay helpers as the CellGemma Studio page
  (``routes/api_cellgemma.py``) and saves a CSV of every gene plus a Markdown
  summary as artifacts.
* ``graph_enrich`` fetches facts for ``protein:<UniProt>`` and
  ``compound:CID<n>`` nodes from UniProt / PubChem (web access required) and
  merges them into the knowledge graph as properties and edges.  Fetched text
  is stored as data and truncated.
* ``compare_jobs`` puts 2–5 jobs side by side (status, model, runtime, outputs
  and numeric metrics found in their outputs) as a Markdown or CSV artifact.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone

from . import graph, graph_policy, tabular
from .artifact_tools import brief, new_artifact
from .tools import (
    ToolContext,
    ToolError,
    ToolSpec,
    _int,
    _job_artifacts,
    _read_text,
    _require_job,
    _require_project,
    _schema,
    _text,
)

CELLGEMMA_TIMEOUT_S = 600
MAX_ENRICH = 10
_UNIPROT_RE = re.compile(r"^(?:[OPQ][0-9][A-Z0-9]{3}[0-9]|[A-NR-Z][0-9](?:[A-Z][A-Z0-9]{2}[0-9]){1,2})(?:-\d+)?$")


# ---------------------------------------------------------------------------
# CellGemma
# ---------------------------------------------------------------------------
def _cellgemma():
    try:
        from ..routes import api_cellgemma
    except Exception as exc:  # noqa: BLE001
        raise ToolError(f"The CellGemma integration is not available: {exc}") from exc
    return api_cellgemma


def _gene_rows(result: dict) -> list[list]:
    rows = []
    for row in result.get("all_genes") or result.get("changes") or []:
        rows.append([row.get("gene"), row.get("direction"), row.get("lfc"), row.get("fold_change"),
                     row.get("pct_change"), row.get("baseline"), row.get("predicted")])
    return rows


def _cellgemma_markdown(result: dict, request: dict) -> str:
    what = request.get("drug_name") or request.get("gene") or request.get("description") or "perturbation"
    lines = [f"# CellGemma prediction: {what}", "", f"**{result.get('headline') or ''}**", ""]
    facts = [("Perturbation", request.get("perturbation_type")), ("Dataset", request.get("dataset")),
             ("SMILES", request.get("smiles")), ("Concentration", request.get("concentration")),
             ("Gene", request.get("gene")), ("Control cell", request.get("cell_index"))]
    cell = result.get("cell") or {}
    if cell.get("cell_line"):
        facts.append(("Cell line", cell.get("cell_line")))
    lines += [f"- {k}: `{v}`" for k, v in facts if v not in (None, "")]
    for label, key in (("Top genes up", "top_up"), ("Top genes down", "top_down")):
        items = result.get(key) or []
        if items:
            lines += ["", f"## {label}", "",
                      tabular.markdown_table(["Gene", "log fold change", "Fold change", "Change %"],
                                             [[r.get("gene"), r.get("lfc"), r.get("fold_change"),
                                               r.get("pct_change")] for r in items])]
    lines += ["", "_Model prediction (CellGemma, self-hosted). Not a measurement; validate experimentally._"]
    return "\n".join(lines)


def cellgemma_predict(ctx: ToolContext, args: dict) -> dict:
    from ..helpers.model_access import denied_message

    denied = denied_message(ctx.db, ctx.user_id, "cellgemma")
    if denied:
        raise ToolError(denied)
    cg = _cellgemma()
    url = cg.endpoint_url(ctx.db)
    if not url:
        raise ToolError("No CellGemma server is connected. An administrator can deploy it under Server Settings → "
                        "Model Library → CellGemma (or set PHONOS_CELLGEMMA_URL).")
    payload = {k: v for k, v in args.items() if k in (
        "kind", "dataset", "smiles", "drug_name", "concentration_um", "gene", "description", "cell_idx",
        "temperature")}
    try:
        body = cg.build_request(payload)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    try:
        from ..helpers import dynamic_timeout

        # Dynamic per model (helpers/dynamic_timeout): a cold GPU gets the longer allowance, a warm one the
        # learned time; the tool's own ceiling keeps a turn from blocking forever.
        limit = min(1800, dynamic_timeout.timeout_for(ctx.db, "cellgemma", base=cg.PREDICT_TIMEOUT_S))
        result = cg.call_predict(url, body, timeout=limit)
    except cg.CellGemmaError as exc:
        raise ToolError(str(exc)) from exc
    request = result.get("request") or body
    what = request.get("drug_name") or request.get("gene") or "perturbation"
    out = {
        "ok": True, "headline": result.get("headline"),
        "count_up": result.get("count_up"), "count_down": result.get("count_down"),
        "top_up": [{"gene": r.get("gene"), "pct_change": r.get("pct_change")} for r in result.get("top_up") or []],
        "top_down": [{"gene": r.get("gene"), "pct_change": r.get("pct_change")} for r in result.get("top_down") or []],
        "request": request, "artifacts": [],
        "summary": f"CellGemma ({request.get('dataset')}, {what}): {result.get('headline')}.",
    }
    events = []
    if args.get("save", True) is not False:
        note = f"CellGemma prediction, dataset {request.get('dataset')}"
        rows = _gene_rows(result)
        if rows:
            csv_text = tabular.to_csv(["gene", "direction", "lfc", "fold_change", "pct_change", "baseline",
                                       "predicted"], rows)
            item, event = new_artifact(ctx, kind="csv", title=f"CellGemma genes · {what}", content=csv_text,
                                       note=note)
            out["artifacts"].append(brief(item))
            events.append(event)
        item, event = new_artifact(ctx, kind="markdown", title=f"CellGemma summary · {what}",
                                   content=_cellgemma_markdown(result, request), note=note)
        out["artifacts"].append(brief(item))
        events.append(event)
    out["_artifact_events"] = events
    return out


# ---------------------------------------------------------------------------
# graph enrichment
# ---------------------------------------------------------------------------
def _graph_scope(ctx: ToolContext, args: dict) -> str:
    scope = (ctx.extras or {}).get("scope")
    if scope is not None:
        if not getattr(scope, "writable", False):
            raise ToolError("This project is read-only for you; the graph cannot be changed.")
        return graph.scope_key(project_id=scope.project_id, user_id=ctx.user_id)
    pid = _int(args.get("project_id"), default=None)
    if pid is not None:
        _require_project(ctx, pid)
    return graph.scope_key(project_id=pid, user_id=ctx.user_id)


def _clip(value, limit: int = 300):
    if isinstance(value, str):
        return " ".join(value.split())[:limit]
    return value


def _enrich_protein(ctx: ToolContext, key: str, ident: str) -> tuple[dict, list[dict], list[dict]]:
    from . import science_tools

    accession = ident.upper()
    if not _UNIPROT_RE.match(accession):
        raise ToolError(f"{ident!r} is not a UniProt accession.")
    data = science_tools.uniprot_entry(ctx, {"accession": accession, "include_sequence": False})
    function = (data.get("annotations") or {}).get("function") or []
    props = {"source": "UniProt", "accession": data.get("accession"), "entry": data.get("entry"),
             "organism": data.get("organism"), "length": data.get("length"),
             "genes": [g for g in data.get("genes") or [] if g][:5],
             "function": _clip(function[0], 600) if function else None,
             "pdb_structure_count": data.get("pdb_structure_count"), "url": data.get("url")}
    nodes, edges = [], []
    for gene in props["genes"][:2]:
        gene_key = "gene:" + re.sub(r"[^A-Za-z0-9_.-]", "", str(gene))[:40]
        if gene_key != "gene:":
            nodes.append({"key": gene_key, "label": "Gene", "name": gene})
            edges.append({"src": key, "dst": gene_key, "rel": "ENCODED_BY"})
    for pdb in (data.get("pdb_structures") or [])[:5]:
        pdb_key = "structure:" + re.sub(r"[^A-Za-z0-9]", "", str(pdb))[:10].upper()
        nodes.append({"key": pdb_key, "label": "Structure", "name": pdb_key.split(":", 1)[1]})
        edges.append({"src": key, "dst": pdb_key, "rel": "HAS_STRUCTURE"})
    return {"name": _clip(data.get("name"), 200), "props": props}, nodes, edges


def _enrich_compound(ctx: ToolContext, key: str, ident: str) -> tuple[dict, list[dict], list[dict]]:
    from . import science_tools

    match = re.match(r"^(?:CID)?(\d{1,12})$", ident, re.I)
    query = {"query": match.group(1), "kind": "cid"} if match else {"query": ident.replace("_", " "), "kind": "name"}
    data = science_tools.pubchem_compound(ctx, query)
    row = data.get("properties") or {}
    props = {"source": "PubChem", "cid": data.get("cid"), "formula": row.get("MolecularFormula"),
             "molecular_weight": row.get("MolecularWeight"),
             "smiles": _clip(row.get("IsomericSMILES") or row.get("CanonicalSMILES"), 400),
             "inchikey": row.get("InChIKey"), "iupac_name": _clip(row.get("IUPACName"), 300),
             "xlogp": row.get("XLogP"), "tpsa": row.get("TPSA"),
             "lipinski_violations": data.get("lipinski_violations"), "url": data.get("url")}
    return {"name": None, "props": props}, [], []


ENRICHERS = {"protein": _enrich_protein, "compound": _enrich_compound}


def graph_enrich(ctx: ToolContext, args: dict) -> dict:
    scope = _graph_scope(ctx, args)
    policy = graph_policy.load(ctx.db, scope)
    if not graph_policy.ingest_allows(policy, "", "enrich"):
        raise ToolError("Public-database enrichment is turned off for this graph (policy: source 'enrich'). "
                        "The user can turn it on in the Graph tab under Selective ingest.")
    keys = [str(k).strip() for k in (args.get("keys") or []) if str(k).strip()]
    if not keys:
        for label in ("Protein", "Compound"):
            keys += [n["key"] for n in graph.search(ctx.db, scope, label=label, limit=MAX_ENRICH)
                     if not (n.get("props") or {}).get("enriched_at")]
        if not keys:
            raise ToolError("Pass node keys like protein:P00533 or compound:CID2244 (no unenriched Protein/"
                            "Compound nodes found).")
    keys = list(dict.fromkeys(keys))[:MAX_ENRICH]
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    nodes, edges, done, skipped = [], [], [], []
    for key in keys:
        prefix, _, ident = key.partition(":")
        enricher = ENRICHERS.get(prefix.lower())
        if not enricher or not ident:
            skipped.append({"key": key, "reason": "only protein:<UniProt> and compound:CID<n> keys are enriched"})
            continue
        if not graph_policy.ingest_allows(policy, graph_policy.normalize_label(prefix), "enrich"):
            skipped.append({"key": key, "reason": f"{prefix.capitalize()} nodes are turned off in this graph's policy"})
            continue
        try:
            existing = graph.get_node(ctx.db, scope, key)
        except graph.GraphError as exc:
            skipped.append({"key": key, "reason": str(exc)})
            continue
        try:
            head, extra_nodes, extra_edges = enricher(ctx, key, ident)
        except ToolError as exc:
            skipped.append({"key": key, "reason": str(exc)[:200]})
            continue
        props = {k: v for k, v in head["props"].items() if v not in (None, "", [])}
        props["enriched_at"] = now
        nodes.append({"key": key, "label": (existing or {}).get("label") or prefix.capitalize(),
                      "name": head.get("name") or (existing or {}).get("name") or ident, "props": props})
        nodes += extra_nodes
        edges += extra_edges
        done.append({"key": key, "facts": sorted(props)})
    result = {"nodes_created": 0, "nodes_updated": 0, "edges_created": 0, "edges_updated": 0}
    if nodes or edges:
        try:
            result = graph.upsert(ctx.db, scope, nodes, edges, source="enrich")
        except graph.GraphError as exc:
            raise ToolError(str(exc)) from exc
    return {
        "ok": bool(done) or not skipped,
        "summary": (f"Enriched {len(done)} node(s)" + (f", skipped {len(skipped)}" if skipped else "")
                    + f"; {result['edges_created']} new edge(s)."),
        "enriched": done, "skipped": skipped, "scope": scope,
        **{k: result[k] for k in ("nodes_created", "nodes_updated", "edges_created", "edges_updated")},
        "graph_changed": bool(nodes or edges),
    }


# ---------------------------------------------------------------------------
# compare jobs
# ---------------------------------------------------------------------------
METRIC_HINTS = ("plddt", "ptm", "iptm", "pae", "confidence", "score", "affinity", "energy", "rmsd", "probability",
                "kd", "ic50", "ki", "loss", "recovery", "identity", "tm_score", "tmscore", "lddt")


def _numeric_items(data, prefix: str = "", depth: int = 0):
    if isinstance(data, dict) and depth <= 1:
        for key, value in list(data.items())[:200]:
            name = f"{prefix}{key}"
            if isinstance(value, bool):
                continue
            if isinstance(value, (int, float)):
                yield name, float(value)
            elif isinstance(value, dict):
                yield from _numeric_items(value, name + ".", depth + 1)


def _job_metrics(outputs: list[dict]) -> dict:
    metrics: dict[str, float] = {}
    for output in outputs[:40]:
        ext = os.path.splitext(output["name"])[1].lower()
        if int(output.get("size") or 0) > 2 * 1024 * 1024:
            continue
        try:
            if ext == ".json":
                text, _ = _read_text(output["path"], 2 * 1024 * 1024)
                items = list(_numeric_items(json.loads(text)))
                items.sort(key=lambda kv: 0 if any(h in kv[0].lower() for h in METRIC_HINTS) else 1)
                for name, value in items[:12]:
                    metrics.setdefault(name[:60], round(value, 4))
            elif ext == ".pdb" and "mean_b_factor" not in metrics:
                text, _ = _read_text(output["path"], 2 * 1024 * 1024)
                values = [float(line[60:66]) for line in text.splitlines()
                          if line.startswith("ATOM") and line[12:16].strip() == "CA" and line[60:66].strip()]
                if values:
                    metrics["mean_b_factor"] = round(sum(values) / len(values), 2)
                    metrics["residues"] = float(len(values))
        except (ToolError, ValueError, OSError):
            continue
        if len(metrics) >= 20:
            break
    return metrics


def compare_jobs(ctx: ToolContext, args: dict) -> dict:
    from ..helpers.models import build_user_model_alias_map, get_supported_model_name

    refs = [str(r).strip() for r in (args.get("job_ids") or []) if str(r).strip()]
    refs = list(dict.fromkeys(refs))
    if not 2 <= len(refs) <= 5:
        raise ToolError('Pass 2 to 5 distinct "job_ids".')
    umap = build_user_model_alias_map(ctx.db)
    jobs = []
    for ref in refs:
        job = _require_job(ctx, ref)
        project = _require_project(ctx, job.get("project_id"))
        outputs = _job_artifacts(project, job)
        model_name = get_supported_model_name(job.get("model"), user_model_map=umap)
        jobs.append({
            "job_id": str(job.get("job_id")), "name": job.get("name"), "model": job.get("model"),
            "model_name": model_name,
            "status": job.get("status"), "project": job.get("project_name"),
            "execution_time_s": job.get("execution_time"),
            "created_at": str(job.get("created_at") or "")[:19], "updated_at": str(job.get("updated_at") or "")[:19],
            "outputs": len(outputs), "output_bytes": sum(int(o.get("size") or 0) for o in outputs),
            "metrics": _job_metrics(outputs),
        })
    metric_names: list[str] = []
    for job in jobs:
        for name in job["metrics"]:
            if name not in metric_names:
                metric_names.append(name)
    metric_names = metric_names[:24]
    fields = [("Name", "name"), ("Model", "model"), ("Status", "status"), ("Project", "project"),
              ("Runtime (s)", "execution_time_s"), ("Created", "created_at"), ("Outputs", "outputs"),
              ("Output bytes", "output_bytes")]
    headers = ["", *[j["job_id"] for j in jobs]]
    rows = [[label, *[j.get(key) for j in jobs]] for label, key in fields]
    rows += [[name, *[j["metrics"].get(name) for j in jobs]] for name in metric_names]
    fmt = str(args.get("artifact") or "markdown").lower()
    out = {"ok": True, "jobs": jobs, "metrics": metric_names,
           "summary": f"Compared {len(jobs)} jobs ({', '.join(sorted({str(j['model']) for j in jobs}))}); "
                      f"{len(metric_names)} metric(s) found in outputs."}
    if fmt in ("markdown", "csv"):
        if fmt == "markdown":
            content = ("# Job comparison\n\n" + tabular.markdown_table(headers, rows, max_rows=200)
                       + "\n\n_Metrics are numeric values read from the jobs' JSON outputs and the mean CA "
                         "B-factor of PDB outputs (pLDDT for predicted structures)._\n")
        else:
            csv_headers = ["job_id", *[key for _, key in fields], *metric_names]
            content = tabular.to_csv(csv_headers, [[j["job_id"], *[j.get(key) for _, key in fields],
                                                    *[j["metrics"].get(m) for m in metric_names]] for j in jobs])
        title = _text(args.get("title"), 160) or f"Job comparison · {', '.join(j['job_id'] for j in jobs)}"[:160]
        item, event = new_artifact(ctx, kind=fmt, title=title, content=content,
                                   note="compare_jobs: " + ", ".join(refs))
        out["artifact"] = brief(item)
        out["_artifact_event"] = event
    return out


# ---------------------------------------------------------------------------
# catalog
# ---------------------------------------------------------------------------
LAB_SPECS: list[ToolSpec] = [
    ToolSpec("cellgemma_predict",
             "Predict single-cell transcriptional response to a perturbation with the self-hosted CellGemma model "
             "(same engine as the CellGemma Studio page). kind=drug (smiles, drug_name, concentration_um, dataset "
             "tahoe/l1000/sciplex/emeraldbay), crispr (gene, dataset k562/hepg2/jurkat/rpe1/norman/vcc), cytokine "
             "(gene, dataset parse/dong) or other (description). Saves a CSV of all genes and a Markdown summary "
             "as artifacts. Slow (up to minutes); a model prediction, not a measurement.",
             _schema({"kind": {"type": "string", "enum": ["drug", "crispr", "cytokine", "other"]},
                      "dataset": {"type": "string"}, "smiles": {"type": "string"}, "drug_name": {"type": "string"},
                      "concentration_um": {"type": "number"}, "gene": {"type": "string"},
                      "description": {"type": "string"},
                      "cell_idx": {"type": "integer", "description": "Control cell index (default 0)"},
                      "temperature": {"type": "number"}, "save": {"type": "boolean"}}, ["kind"]),
             cellgemma_predict, "Models", mutates=True),
    ToolSpec("graph_enrich",
             "Fetch facts for knowledge-graph nodes from UniProt (protein:<accession>: name, organism, genes, "
             "function, PDB structures → Gene/Structure nodes) and PubChem (compound:CID<n> or compound:<name>: "
             "formula, MW, SMILES, InChIKey, XLogP, TPSA, Lipinski) and merge them as props and edges. Without "
             "keys, enriches up to 10 not-yet-enriched Protein/Compound nodes.",
             _schema({"keys": {"type": "array", "items": {"type": "string"}, "maxItems": MAX_ENRICH},
                      "project_id": {"type": "integer"}}),
             graph_enrich, "Graph", network=True, mutates=True),
    ToolSpec("compare_jobs",
             "Compare 2-5 jobs side by side: status, model, runtime, outputs and numeric metrics found in their "
             "outputs (JSON scores such as pLDDT/pTM/affinity, mean B-factor of PDB files). Saves a Markdown "
             "(default) or CSV artifact; artifact=none returns data only.",
             _schema({"job_ids": {"type": "array", "items": {"type": "string"}, "minItems": 2, "maxItems": 5},
                      "artifact": {"type": "string", "enum": ["markdown", "csv", "none"]},
                      "title": {"type": "string"}}, ["job_ids"]),
             compare_jobs, "Jobs", mutates=True),
]

__all__ = ["LAB_SPECS"]
