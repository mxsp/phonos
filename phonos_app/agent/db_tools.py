"""Pandora tools for more scientific databases: ChEMBL (bioactivity), AlphaFold DB
(predicted structures), Ensembl (genes) and STRING (protein interactions).

All requests go to fixed public APIs through :mod:`websearch` (public hosts only,
checked redirects, size cap).  Tools that find relationships can write them into
the knowledge graph with their provenance (``add_to_graph``): ChEMBL activities as
``ACTIVE_AGAINST`` edges carrying the pChEMBL value, STRING partners as
``INTERACTS_WITH`` edges carrying the combined score as confidence.
"""

from __future__ import annotations

import urllib.parse

from . import artifacts, graph
from .platform_tools import _graph_scope, _scope_project
from .science_tools import _get_json, _get_text, _q
from .tools import ToolContext, ToolError, ToolSpec, _int, _schema, _text

CHEMBL = "https://www.ebi.ac.uk/chembl/api/data"
ALPHAFOLD = "https://alphafold.ebi.ac.uk/api"
ENSEMBL = "https://rest.ensembl.org"
STRING = "https://string-db.org/api/json"


def _graph_write(ctx: ToolContext, args: dict, nodes: list[dict], edges: list[dict], source: str) -> str:
    scope = _graph_scope(ctx, args, write=True)
    try:
        stats = graph.upsert(ctx.db, scope, nodes, edges, source=source, chat_id=ctx.chat_id)
    except graph.GraphError as exc:
        return f" Not added to the graph: {exc}"
    return (f" Graph: {stats['nodes_created']} new nodes, {stats['edges_created']} new and "
            f"{stats['edges_updated']} updated relationships.")


# ---------------------------------------------------------------------------
# ChEMBL
# ---------------------------------------------------------------------------
def chembl_search(ctx: ToolContext, args: dict) -> dict:
    query = _text(args.get("query"), 200)
    if not query:
        raise ToolError("Pass a query (target name or gene, or a compound name).")
    kind = "molecule" if str(args.get("kind") or "target").lower().startswith("mol") else "target"
    limit = max(1, min(_int(args.get("limit"), default=10) or 10, 25))
    data = _get_json(f"{CHEMBL}/{kind}/search.json?q={_q(query)}&limit={limit}")
    if kind == "target":
        rows = [{"chembl_id": t.get("target_chembl_id"), "name": t.get("pref_name"), "organism": t.get("organism"),
                 "type": t.get("target_type"),
                 "uniprot": [c.get("accession") for c in (t.get("target_components") or []) if c.get("accession")][:4]}
                for t in data.get("targets") or []]
    else:
        rows = []
        for m in data.get("molecules") or []:
            props = m.get("molecule_properties") or {}
            rows.append({"chembl_id": m.get("molecule_chembl_id"), "name": m.get("pref_name"),
                         "max_phase": m.get("max_phase"), "type": m.get("molecule_type"),
                         "smiles": (m.get("molecule_structures") or {}).get("canonical_smiles"),
                         "mw": props.get("full_mwt"), "alogp": props.get("alogp"),
                         "ro5_violations": props.get("num_ro5_violations")})
    return {"ok": True, "summary": f"{len(rows)} ChEMBL {kind}s for \"{query}\".", "results": rows,
            "hint": "chembl_activities(target=… or molecule=…) lists measured potencies."}


def chembl_activities(ctx: ToolContext, args: dict) -> dict:
    target = _text(args.get("target"), 30).upper()
    molecule = _text(args.get("molecule"), 30).upper()
    if not target and not molecule:
        raise ToolError("Pass target (e.g. CHEMBL203) or molecule (e.g. CHEMBL941) as a ChEMBL id.")
    limit = max(1, min(_int(args.get("limit"), default=20) or 20, 100))
    params = {"limit": str(limit), "pchembl_value__isnull": "false", "order_by": "-pchembl_value"}
    if target:
        params["target_chembl_id"] = target
    if molecule:
        params["molecule_chembl_id"] = molecule
    types = args.get("types") or []
    if isinstance(types, str):
        types = [t.strip() for t in types.split(",") if t.strip()]
    if types:
        params["standard_type__in"] = ",".join(str(t) for t in types[:6])
    data = _get_json(f"{CHEMBL}/activity.json?" + urllib.parse.urlencode(params))
    rows = []
    shared_smiles = None
    for idx, a in enumerate(data.get("activities") or []):
        smi = a.get("canonical_smiles")
        if molecule and idx == 0 and smi:
            shared_smiles = smi
        row = {
            "type": a.get("standard_type"),
            "relation": a.get("standard_relation"),
            "value": a.get("standard_value"),
            "units": a.get("standard_units"),
            "pchembl": a.get("pchembl_value"),
            "molecule": a.get("molecule_chembl_id"),
            "molecule_name": a.get("molecule_pref_name"),
            "target": a.get("target_chembl_id"),
            "target_name": a.get("target_pref_name"),
            "organism": a.get("target_organism"),
            "assay_type": a.get("assay_type"),
            "assay": (a.get("assay_description") or "")[:160],
            "activity_id": a.get("activity_id"),
            "document": a.get("document_chembl_id"),
            "year": a.get("document_year"),
        }
        if not (molecule and shared_smiles and smi == shared_smiles and idx > 0):
            row["smiles"] = smi
        rows.append(row)
    top_bits = []
    for r in rows[:5]:
        mol = r["molecule_name"] or r["molecule"] or "?"
        tgt = r["target_name"] or r["target"] or "?"
        val = f"{r['relation'] or ''}{r['value']} {r['units'] or ''}".strip()
        pc = f" (pChEMBL {r['pchembl']})" if r["pchembl"] else ""
        top_bits.append(f"{mol} vs {tgt}: {r['type'] or 'act'} {val}{pc}")
    summary = f"{len(rows)} measured activities (pChEMBL, strongest first)."
    if top_bits:
        summary += " Top: " + "; ".join(top_bits) + "."
    if args.get("add_to_graph") and rows:
        nodes, edges = [], []
        for r in rows:
            if not (r["molecule"] and r["target"]):
                continue
            nodes.append({"key": f"compound:{r['molecule']}", "label": "Compound", "name": r["molecule_name"] or r["molecule"],
                          "props": {"chembl_id": r["molecule"], "smiles": r.get("smiles") or shared_smiles}})
            nodes.append({"key": f"target:{r['target']}", "label": "Target", "name": r["target_name"] or r["target"],
                          "props": {"chembl_id": r["target"], "organism": r["organism"]}})
            pchembl = float(r["pchembl"]) if r["pchembl"] else None
            edges.append({"src": f"compound:{r['molecule']}", "dst": f"target:{r['target']}", "rel": "ACTIVE_AGAINST",
                          "props": {"type": r["type"], "value": r["value"], "units": r["units"], "pchembl": pchembl},
                          "confidence": min(1.0, pchembl / 10) if pchembl else None,
                          "evidence": f"ChEMBL activity {r['activity_id']}" + (f" ({r['document']})" if r["document"] else "")})
        # one node per key
        unique = {n["key"]: n for n in nodes}
        summary += _graph_write(ctx, args, list(unique.values()), edges, "chembl")
        out = {"ok": True, "summary": summary, "activities": rows, "graph_changed": True}
        if shared_smiles:
            out["smiles"] = shared_smiles
        return out
    out = {"ok": True, "summary": summary, "activities": rows}
    if shared_smiles:
        out["smiles"] = shared_smiles
    return out


# ---------------------------------------------------------------------------
# AlphaFold DB
# ---------------------------------------------------------------------------
def alphafold_entry(ctx: ToolContext, args: dict) -> dict:
    accession = _text(args.get("uniprot"), 20).upper()
    if not accession:
        raise ToolError("Pass uniprot, a UniProt accession such as P69905.")
    data = _get_json(f"{ALPHAFOLD}/prediction/{_q(accession)}")
    if not isinstance(data, list) or not data:
        raise ToolError(f"AlphaFold DB has no prediction for {accession}.")
    entry = data[0]
    info = {
        "entry": entry.get("entryId"), "uniprot": entry.get("uniprotAccession"), "gene": entry.get("gene"),
        "description": entry.get("uniprotDescription"), "organism": entry.get("organismScientificName"),
        "length": (entry.get("uniprotEnd") or 0) - (entry.get("uniprotStart") or 1) + 1 if entry.get("uniprotEnd") else None,
        "mean_plddt": entry.get("globalMetricValue"),
        "fraction_plddt": {k: entry.get(f) for k, f in (("very_high", "fractionPlddtVeryHigh"), ("confident", "fractionPlddtConfident"),
                                                      ("low", "fractionPlddtLow"), ("very_low", "fractionPlddtVeryLow"))
                           if entry.get(f) is not None},
        "version": entry.get("latestVersion"), "model_date": entry.get("modelCreatedDate"),
        "pdb_url": entry.get("pdbUrl"), "cif_url": entry.get("cifUrl"), "pae_image": entry.get("paeImageUrl"),
        "page": f"https://alphafold.ebi.ac.uk/entry/{accession}",
    }
    result = {"ok": True, "prediction": info,
              "summary": (f"AlphaFold model {info['entry']} for {info['description'] or accession}"
                          f" ({info['organism'] or ''}), mean pLDDT {info['mean_plddt']}.")}
    if args.get("show") and info["pdb_url"] and not (ctx.extras or {}).get("observe"):  # no artifact in an AutoEvolve episode
        text = _get_text(info["pdb_url"], accept="chemical/x-pdb,text/plain")
        project_id = _scope_project(ctx)
        try:
            item = artifacts.create(ctx.db, user_id=ctx.user_id, chat_id=ctx.chat_id, project_id=project_id,
                                    kind="pdb", title=f"AlphaFold {accession}" + (f" ({info['gene']})" if info["gene"] else ""),
                                    content=text, note=f"AlphaFold DB {info['entry']} v{info['version']}; "
                                                       f"mean pLDDT {info['mean_plddt']} (B-factor column).")
        except artifacts.ArtifactError as exc:
            result["summary"] += f" The model was not opened: {exc}"
            return result
        result["artifact"] = {k: item.get(k) for k in ("uid", "version", "kind", "title")}
        result["summary"] += f" Opened as artifact {item['uid']} beside the chat (pLDDT is in the B-factor column)."
        result["_artifact_event"] = artifacts.event_payload(item, action="created", display="panel")
    return result


# ---------------------------------------------------------------------------
# Ensembl
# ---------------------------------------------------------------------------
def ensembl_lookup(ctx: ToolContext, args: dict) -> dict:
    ident = _text(args.get("gene"), 60)
    if not ident:
        raise ToolError("Pass gene: a symbol (TP53) or an Ensembl id (ENSG…).")
    species = _text(args.get("species"), 60).lower().replace(" ", "_") or "homo_sapiens"
    if ident.upper().startswith("ENS"):
        url = f"{ENSEMBL}/lookup/id/{_q(ident)}?content-type=application/json"
    else:
        url = f"{ENSEMBL}/lookup/symbol/{_q(species)}/{_q(ident)}?content-type=application/json"
    data = _get_json(url)
    if not isinstance(data, dict) or not data.get("id"):
        raise ToolError(f"Ensembl has no gene {ident} for {species}.")
    gene = {
        "id": data.get("id"), "symbol": data.get("display_name"), "description": data.get("description"),
        "biotype": data.get("biotype"), "species": data.get("species"), "assembly": data.get("assembly_name"),
        "location": f"{data.get('seq_region_name')}:{data.get('start')}-{data.get('end')}"
                    f" ({'+' if data.get('strand') == 1 else '-'})",
        "canonical_transcript": data.get("canonical_transcript"),
        "page": f"https://www.ensembl.org/id/{data.get('id')}",
    }
    if args.get("uniprot", True):
        try:
            xrefs = _get_json(f"{ENSEMBL}/xrefs/id/{_q(gene['id'])}?content-type=application/json;external_db=Uniprot%2FSWISSPROT")
            gene["uniprot"] = sorted({x.get("primary_id") for x in xrefs or [] if x.get("primary_id")})[:6]
        except ToolError:
            pass
    return {"ok": True, "summary": f"{gene['symbol']} ({gene['id']}): {gene['biotype']}, {gene['location']}.",
            "gene": gene}


# ---------------------------------------------------------------------------
# STRING
# ---------------------------------------------------------------------------
def string_interactions(ctx: ToolContext, args: dict) -> dict:
    proteins = args.get("proteins") or []
    if isinstance(proteins, str):
        proteins = [p.strip() for p in proteins.replace("\n", ",").split(",") if p.strip()]
    proteins = [str(p)[:40] for p in proteins][:20]
    if not proteins:
        raise ToolError("Pass proteins: one or more gene names or UniProt accessions.")
    species = _int(args.get("species"), default=9606) or 9606
    min_score = max(150, min(_int(args.get("min_score"), default=700) or 700, 999))
    limit = max(1, min(_int(args.get("limit"), default=10) or 10, 50))
    params = {"identifiers": "\r".join(proteins), "species": str(species), "required_score": str(min_score),
              "caller_identity": "phonos"}
    if len(proteins) == 1:
        params["limit"] = str(limit)
        endpoint = "interaction_partners"
    else:
        endpoint = "network"
    data = _get_json(f"{STRING}/{endpoint}?" + urllib.parse.urlencode(params))
    rows = []
    for item in data if isinstance(data, list) else []:
        rows.append({"a": item.get("preferredName_A"), "b": item.get("preferredName_B"),
                     "score": item.get("score"),
                     "evidence": {k: item.get(f) for k, f in (("experiments", "escore"), ("databases", "dscore"),
                                                             ("textmining", "tscore"), ("coexpression", "ascore"))
                                  if item.get(f)}})
    rows.sort(key=lambda r: r["score"] or 0, reverse=True)
    summary = f"{len(rows)} STRING interactions (score ≥ {min_score / 1000:.2f}, species {species})."
    result = {"ok": True, "interactions": rows[:200], "page": "https://string-db.org/network/" + _q(proteins[0])}
    if args.get("add_to_graph") and rows:
        nodes = {}
        edges = []
        for r in rows[:200]:
            for name in (r["a"], r["b"]):
                if name:
                    nodes[name] = {"key": f"gene:{name}", "label": "Gene", "name": name}
            if r["a"] and r["b"]:
                edges.append({"src": f"gene:{r['a']}", "dst": f"gene:{r['b']}", "rel": "INTERACTS_WITH",
                              "props": {"string": r["evidence"]}, "confidence": r["score"],
                              "evidence": f"STRING (species {species})"})
        summary += _graph_write(ctx, args, list(nodes.values()), edges, "string")
        result["graph_changed"] = True
    result["summary"] = summary
    return result


DB_SPECS = [
    ToolSpec("chembl_search",
             "Search ChEMBL for drug targets (kind=target: name, gene, organism, UniProt) or compounds "
             "(kind=molecule: name, max clinical phase, SMILES, MW, logP).",
             _schema({"query": {"type": "string"}, "kind": {"type": "string", "enum": ["target", "molecule"]},
                      "limit": {"type": "integer"}}, ["query"]),
             chembl_search, "Science", network=True),
    ToolSpec("chembl_activities",
             "Measured bioactivities from ChEMBL for a target or a compound (ChEMBL ids), strongest first: type "
             "(IC50, Ki, Kd, EC50 …), value, units, pChEMBL, assay and source document. add_to_graph=true records "
             "them as Compound –ACTIVE_AGAINST→ Target edges with the activity as evidence.",
             _schema({"target": {"type": "string"}, "molecule": {"type": "string"},
                      "types": {"type": "array", "items": {"type": "string"}}, "limit": {"type": "integer"},
                      "add_to_graph": {"type": "boolean"}}),
             chembl_activities, "Science", network=True),
    ToolSpec("alphafold_entry",
             "The AlphaFold DB prediction for a UniProt accession: mean pLDDT and confidence bands, model version, "
             "file and PAE links. show=true downloads the model and opens it in 3D beside the chat.",
             _schema({"uniprot": {"type": "string"}, "show": {"type": "boolean"}}, ["uniprot"]),
             alphafold_entry, "Science", network=True),
    ToolSpec("ensembl_lookup",
             "Look up a gene in Ensembl by symbol and species (default homo_sapiens) or by Ensembl id: id, "
             "description, biotype, location and assembly, canonical transcript, UniProt accessions.",
             _schema({"gene": {"type": "string"}, "species": {"type": "string"}, "uniprot": {"type": "boolean"}},
                     ["gene"]),
             ensembl_lookup, "Science", network=True),
    ToolSpec("string_interactions",
             "Protein–protein interactions from STRING: the partners of one protein, or the network among several. "
             "Scores 0–1 with the kinds of evidence (experiments, databases, text mining, co-expression). species is "
             "an NCBI taxon id (9606 human, 10090 mouse, 559292 yeast). add_to_graph=true records Gene "
             "–INTERACTS_WITH→ Gene edges with the score as confidence.",
             _schema({"proteins": {"type": "array", "items": {"type": "string"}}, "species": {"type": "integer"},
                      "min_score": {"type": "integer", "description": "150-999, default 700 (high confidence)"},
                      "limit": {"type": "integer"}, "add_to_graph": {"type": "boolean"}}, ["proteins"]),
             string_interactions, "Science", network=True),
]
