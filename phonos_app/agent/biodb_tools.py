"""Copilot tools for genes, variants, pathways, drugs and interactions.

NCBI Entrez (Gene, ClinVar, GenBank, GEO, SRA …), Ensembl VEP, gnomAD, the GWAS Catalog, the Human Protein
Atlas, GTEx, Reactome, KEGG, QuickGO, InterPro, Open Targets, ClinicalTrials.gov, openFDA, BindingDB, BioGRID
and OMIM.

All requests go to fixed public APIs through :mod:`websearch`, which spaces them to each service's limit and adds
the API keys an administrator stored (``helpers/service_keys.py``); no key ever passes through a tool argument or
result.  Lookups run off the server's event loop.  They are read-only and touch no project data, except
``biogrid_interactions(add_to_graph=true)``.
"""

from __future__ import annotations

import html
import json
import re
import urllib.parse

from ..helpers import service_keys
from . import concurrency, websearch
from .tools import ToolContext, ToolError, ToolSpec, _float, _int, _schema, _text

EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
ENSEMBL = "https://rest.ensembl.org"
GNOMAD = "https://gnomad.broadinstitute.org/api"
GWAS = "https://www.ebi.ac.uk/gwas/rest/api/v2/associations"
HPA = "https://www.proteinatlas.org"
GTEX = "https://gtexportal.org/api/v2"
REACTOME = "https://reactome.org/ContentService"
KEGG = "https://rest.kegg.jp"
QUICKGO = "https://www.ebi.ac.uk/QuickGO/services/annotation/search"
INTERPRO = "https://www.ebi.ac.uk/interpro/api/entry/all/protein/uniprot"
UNIPROT = "https://rest.uniprot.org/uniprotkb/search"
OPENTARGETS = "https://api.platform.opentargets.org/api/v4/graphql"
TRIALS = "https://clinicaltrials.gov/api/v2/studies"
OPENFDA = "https://api.fda.gov/drug"
BINDINGDB = "https://bindingdb.org/rest/getLigandsByUniprots"
BIOGRID = "https://webservice.thebiogrid.org/interactions/"
OMIM = "https://api.omim.org/api"

NODE_GENES, NODE_VARIANTS, NODE_PATHWAYS = "pack:omics.genes", "pack:omics.variants", "pack:omics.pathways"
NODE_DRUGS, NODE_INTERACTIONS = "pack:omics.drugs", "pack:omics.interactions"

TAXA = {"human": 9606, "homo sapiens": 9606, "mouse": 10090, "mus musculus": 10090, "rat": 10116,
        "rattus norvegicus": 10116, "yeast": 559292, "zebrafish": 7955, "danio rerio": 7955, "fly": 7227,
        "drosophila melanogaster": 7227, "worm": 6239, "caenorhabditis elegans": 6239, "e. coli": 83333}
_ACCESSION = re.compile(r"^(?:[OPQ][0-9][A-Z0-9]{3}[0-9]|[A-NR-Z][0-9](?:[A-Z][A-Z0-9]{2}[0-9]){1,2})$")
_GENE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,39}$")


# ---------------------------------------------------------------------------
# requests
# ---------------------------------------------------------------------------
def _fetch(url: str, accept: str = "application/json") -> str:
    """Text of a fixed API URL; a 404 means "no such record" (ToolError kind not_found)."""
    try:
        text, _ctype = concurrency.offload(websearch._open, url, accept=accept)
    except websearch.WebError as exc:
        raise ToolError(str(exc), kind="not_found" if "HTTP 404" in str(exc) else "unavailable") from exc
    return text


def _parse(text: str):
    try:
        return json.loads(text)
    except ValueError as exc:
        raise ToolError("The service did not return JSON.", kind="unavailable") from exc


def _json(url: str, params: dict | None = None):
    return _parse(_fetch(url + ("?" + urllib.parse.urlencode(params) if params else "")))


def _graphql(url: str, query: str, variables: dict) -> dict:
    try:
        text = concurrency.offload(websearch.post_json, url, {"query": query, "variables": variables})
    except websearch.WebError as exc:
        raise ToolError(str(exc), kind="unavailable") from exc
    answer = _parse(text)
    data = answer.get("data") if isinstance(answer, dict) else None
    if not data:
        errors = (answer.get("errors") if isinstance(answer, dict) else None) or [{}]
        raise ToolError("The service refused the query: " + str(errors[0].get("message") or "no data")[:200],
                        kind="unavailable")
    return data


def _q(value) -> str:
    return urllib.parse.quote(str(value), safe="")


def _limit(args: dict, default: int, top: int) -> int:
    return max(1, min(_int(args.get("limit"), default=default) or default, top))


def _plain(value, limit: int = 400) -> str:
    text = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", str(value or "")))).strip()
    return text[:limit - 1] + "…" if len(text) > limit else text


def _list(value) -> list[str]:
    if isinstance(value, str):
        value = re.split(r"[,;\s]+", value)
    return [str(v).strip()[:60] for v in value or [] if str(v).strip()]


def _num(value, digits: int = 4):
    try:
        return float(f"{float(value):.{digits}g}")
    except (TypeError, ValueError):
        return None


def _taxon(value, default: int = 9606) -> int:
    text = str(value or "").strip().lower()
    if not text:
        return default
    if text.isdigit():
        return int(text)
    if text in TAXA:
        return TAXA[text]
    raise ToolError(f"Unknown species {value!r}. Use an NCBI taxon id or one of: human, mouse, rat, yeast, zebrafish, "
                    "fly, worm.", kind="invalid_args")


def _gene_symbol(args: dict, key: str = "gene") -> str:
    gene = _text(args.get(key), 60)
    if not gene:
        raise ToolError(f'Parameter "{key}" is required (a gene symbol such as TP53, or an Ensembl id).',
                        kind="invalid_args")
    if not _GENE.match(gene):
        raise ToolError(f"{gene!r} is not a gene symbol or id.", kind="invalid_args")
    return gene


def _ensembl_gene(gene: str, species: str = "homo_sapiens") -> dict:
    """``{"id", "symbol", …}`` of a gene symbol or Ensembl gene id."""
    path = f"id/{_q(gene.split('.')[0].upper())}" if re.match(r"^ENS[A-Z]*G\d+", gene, re.I) \
        else f"symbol/{species}/{_q(gene)}"
    try:
        data = _json(f"{ENSEMBL}/lookup/{path}", {"content-type": "application/json"})
    except ToolError as exc:
        # Ensembl answers 400 for an unknown symbol.
        if "HTTP 400" in str(exc) or exc.kind == "not_found":
            raise ToolError(f"Ensembl knows no gene {gene!r} in {species.replace('_', ' ')}. Check the symbol with "
                            "ncbi_gene (it also searches aliases).", kind="not_found") from exc
        raise
    return {"id": data.get("id"), "symbol": data.get("display_name") or gene}


def _accession(value, taxon: int = 9606) -> tuple[str, str]:
    """``(UniProt accession, label)`` from an accession or a gene symbol (reviewed entry)."""
    text = _text(value, 60)
    if not text:
        raise ToolError('Parameter "protein" is required (a UniProt accession such as P04637, or a gene symbol).',
                        kind="invalid_args")
    if _ACCESSION.match(text.upper()):
        return text.upper(), text.upper()
    if not _GENE.match(text):
        raise ToolError(f"{text!r} is neither a UniProt accession nor a gene symbol.", kind="invalid_args")
    rows = _json(UNIPROT, {"query": f"gene_exact:{text} AND organism_id:{taxon} AND reviewed:true", "size": "1",
                           "fields": "accession", "format": "json"}).get("results") or []
    if not rows:
        raise ToolError(f"UniProt has no reviewed protein for gene {text} in taxon {taxon}.", kind="not_found")
    accession = rows[0]["primaryAccession"]
    return accession, f"{text} ({accession})"


# ---------------------------------------------------------------------------
# NCBI Entrez
# ---------------------------------------------------------------------------
ENTREZ_DBS = {
    "gene": "genes", "protein": "protein sequences", "nuccore": "nucleotide sequences (GenBank, RefSeq)",
    "gds": "GEO expression series and datasets", "sra": "sequencing runs", "bioproject": "projects",
    "biosample": "samples", "assembly": "genome assemblies", "taxonomy": "organisms", "snp": "dbSNP variants",
    "clinvar": "clinical variants", "structure": "3D structures", "cdd": "conserved domains", "mesh": "MeSH terms",
    "medgen": "medical genetics concepts", "omim": "OMIM entry titles", "pmc": "full-text articles",
}


def _esearch(db: str, term: str, limit: int, **extra) -> tuple[int, list[str]]:
    data = _json(f"{EUTILS}/esearch.fcgi", {"db": db, "term": term, "retmode": "json", "retmax": str(limit), **extra})
    found = data.get("esearchresult") or {}
    if found.get("ERROR"):
        raise ToolError(f"NCBI could not read the query: {found['ERROR']}", kind="invalid_args")
    return int(found.get("count") or 0), list(found.get("idlist") or [])


def _esummary(db: str, ids: list[str]) -> list[dict]:
    if not ids:
        return []
    result = _json(f"{EUTILS}/esummary.fcgi", {"db": db, "id": ",".join(ids), "retmode": "json"}).get("result") or {}
    return [{"uid": uid, **result[uid]} for uid in result.get("uids") or ids if isinstance(result.get(uid), dict)
            and not result[uid].get("error")]


def _gene_row(row: dict) -> dict:
    where = (row.get("genomicinfo") or [{}])[0]
    start, stop = where.get("chrstart"), where.get("chrstop")
    location = None
    if start is not None and stop is not None:
        # Entrez coordinates are zero-based; start > stop marks the minus strand.
        location = f"{where.get('chraccver')}:{min(start, stop) + 1}-{max(start, stop) + 1} ({'-' if start > stop else '+'})"
    return {
        "gene_id": row["uid"], "symbol": row.get("name"), "name": row.get("description"),
        "organism": (row.get("organism") or {}).get("scientificname"),
        "taxon": (row.get("organism") or {}).get("taxid"),
        "map_location": row.get("maplocation") or None, "location": location,
        "aliases": [a.strip() for a in str(row.get("otheraliases") or "").split(",") if a.strip()][:15],
        "mim": row.get("mim") or None, "summary": _plain(row.get("summary"), 1500) or None,
        "url": f"https://www.ncbi.nlm.nih.gov/gene/{row['uid']}",
    }


def ncbi_gene(ctx: ToolContext, args: dict) -> dict:
    gene = _text(args.get("gene") or args.get("symbol"), 60)
    if not gene:
        raise ToolError('Parameter "gene" is required (symbol, alias or NCBI gene id).', kind="invalid_args")
    organism = _text(args.get("organism"), 80) or "human"
    if gene.isdigit():
        ids, total = [gene], 1
    else:
        name = re.sub(r'["\[\]]', " ", gene).strip()
        species = re.sub(r'["\[\]]', " ", organism).strip()
        base = f'"{species}"[Organism] AND alive[prop]'
        total, ids = _esearch("gene", f'"{name}"[Preferred Symbol] AND {base}', 3)
        if not ids:  # an alias, an old symbol or a name
            total, ids = _esearch("gene", f'"{name}"[Gene Name] AND {base}', 5, sort="relevance")
        if not ids:
            total, ids = _esearch("gene", f"{name} AND {base}", 5, sort="relevance")
    rows = [_gene_row(r) for r in _esummary("gene", ids)]
    if not rows:
        raise ToolError(f"NCBI Gene has no entry for {gene!r} in {organism}.", kind="not_found")
    first = rows[0]
    out = {"ok": True, **first,
           "summary_text": first.pop("summary"),
           "summary": f"{first['symbol']} (NCBI Gene {first['gene_id']}): {first['name']}, {first['organism']}."}
    if len(rows) > 1:
        out["other_matches"] = [{k: r[k] for k in ("gene_id", "symbol", "name")} for r in rows[1:]]
    return out


def _entrez_row(db: str, row: dict) -> dict:
    if db == "gene":
        return _gene_row(row) | {"summary": _plain(row.get("summary"), 300) or None}
    uid = row["uid"]
    organism = row.get("organism") or row.get("taxon") or row.get("scientificname") or row.get("speciesname")
    if isinstance(organism, dict):
        organism = organism.get("scientificname")
    out = {
        "uid": uid,
        "accession": row.get("accessionversion") or row.get("accession") or row.get("project_acc")
        or row.get("assemblyaccession") or row.get("pdbacc") or (f"rs{row['snp_id']}" if row.get("snp_id") else None),
        "title": _plain(row.get("title") or row.get("project_title") or row.get("assemblyname") or row.get("pdbdescr")
                        or row.get("caption"), 300),
        "organism": organism or row.get("organism_name"), "length": row.get("slen"),
        "type": row.get("gdstype") or row.get("moltype") or row.get("rank") or row.get("project_data_type")
        or row.get("assemblystatus"),
        "samples": row.get("n_samples"), "date": row.get("pdat") or row.get("updatedate") or row.get("pubdate"),
        "genes": [g.get("name") or g.get("symbol") for g in row.get("genes") or [] if isinstance(g, dict)][:6] or None,
        "summary": _plain(row.get("summary") or row.get("project_description") or row.get("ds_scopenote"), 400) or None,
        "url": f"https://www.ncbi.nlm.nih.gov/{db}/{uid}",
    }
    if db == "sra":
        xml, runs = html.unescape(str(row.get("expxml") or "")), html.unescape(str(row.get("runs") or ""))

        def grab(pattern: str, text: str = xml):
            match = re.search(pattern, text)
            return _plain(match.group(1), 300) if match else None

        out.update({"title": grab(r"<Title>(.*?)</Title>"), "accession": grab(r'<Experiment acc="([^"]+)"'),
                    "organism": grab(r'ScientificName="([^"]+)"'), "platform": grab(r'instrument_model="([^"]+)"'),
                    "strategy": grab(r"<LIBRARY_STRATEGY>(.*?)</LIBRARY_STRATEGY>"),
                    "runs": re.findall(r'<Run acc="([^"]+)"', runs)[:10]})
    elif db == "gds" and str(row.get("accession") or "").startswith("GSE"):
        out["url"] = f"https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi?acc={row['accession']}"
        out["pmids"] = row.get("pubmedids") or None
    elif db == "mesh":
        names = row.get("ds_meshterms") or []
        out["title"], out["synonyms"] = (names[0] if names else None), names[1:8]
    elif db == "taxonomy":
        out["title"] = row.get("commonname") or row.get("scientificname")
    elif db == "clinvar":
        out["classification"] = (row.get("germline_classification") or {}).get("description")
    return {k: v for k, v in out.items() if v not in (None, "", [])}


def ncbi_search(ctx: ToolContext, args: dict) -> dict:
    db = _text(args.get("database"), 20).lower()
    db = {"geo": "gds", "nucleotide": "nuccore", "genbank": "nuccore", "dbsnp": "snp"}.get(db, db)
    query = _text(args.get("query"), 500)
    if db not in ENTREZ_DBS or not query:
        raise ToolError('Pass "query" and "database", one of: ' + ", ".join(ENTREZ_DBS) + " (papers: pubmed_search).",
                        kind="invalid_args")
    limit = _limit(args, 10, 50)
    extra = {"retstart": str(max(0, _int(args.get("offset"), default=0) or 0))}
    if db != "pmc":
        extra["sort"] = "relevance"
    total, ids = _esearch(db, query, limit, **extra)
    rows = [_entrez_row(db, row) for row in _esummary(db, ids)]
    out = {"ok": True, "database": db, "total": total, "results": rows,
           "summary": f"{len(rows)} of {total} NCBI {db} records ({ENTREZ_DBS[db]}) for {query!r}."}
    if db in ("protein", "nuccore") and rows:
        out["hint"] = "ncbi_fetch(database, id=<accession>) returns the sequence."
    return out


def ncbi_fetch(ctx: ToolContext, args: dict) -> dict:
    ident = _text(args.get("id"), 40)
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9_.|-]{2,39}$", ident):
        raise ToolError('Parameter "id" is required: an accession such as NM_000546.6, NP_000537.3 or NC_045512.2.',
                        kind="invalid_args")
    db = _text(args.get("database"), 20).lower()
    db = {"nucleotide": "nuccore", "genbank": "nuccore"}.get(db, db)
    if db not in ("protein", "nuccore"):
        db = "protein" if re.match(r"^([ANXYW]P_|[A-Z]{3}\d{5})", ident) else "nuccore"
    style = "gb" if str(args.get("format") or "").lower() in ("gb", "genbank", "gp", "genpept") else "fasta"
    params = {"db": db, "id": ident, "retmode": "text",
              "rettype": "fasta" if style == "fasta" else ("gb" if db == "nuccore" else "gp")}
    start, stop = _int(args.get("start"), default=None), _int(args.get("end"), default=None)
    limit = 60000
    if start or stop:
        start = max(1, start or 1)
        if stop and stop < start:
            raise ToolError("end is before start.", kind="invalid_args")
        params.update({"seq_start": str(start), "seq_stop": str(min(stop or start + limit - 1, start + limit - 1))})
    else:
        rows = _esummary(db, [ident])
        length = int((rows[0].get("slen") if rows else 0) or 0)
        if length > limit:
            raise ToolError(f"{ident} is {length:,} residues long ({_plain(rows[0].get('title'), 120)}). Pass start and "
                            f"end for a range of at most {limit:,}.", kind="invalid_args")
    if str(args.get("strand") or "") in ("-1", "-", "minus") and db == "nuccore":
        params["strand"] = "2"
    text = _fetch(f"{EUTILS}/efetch.fcgi?" + urllib.parse.urlencode(params), accept="text/plain").strip()
    if not text.startswith(">" if style == "fasta" else "LOCUS"):
        raise ToolError(f"NCBI {db} has no record {ident!r}.", kind="not_found")
    if style == "gb":
        return {"ok": True, "id": ident, "database": db, "format": "genbank", "text": text[:limit],
                "truncated": len(text) > limit, "summary": f"GenBank record {ident}, {len(text):,} characters."}
    header, _, body = text.partition("\n")
    sequence = re.sub(r"\s+", "", body)
    return {"ok": True, "id": ident, "database": db, "format": "fasta", "header": header[1:], "length": len(sequence),
            "range": [start, start + len(sequence) - 1] if start else None, "sequence": sequence,
            "summary": f"{header[1:160]}: {len(sequence):,} {'aa' if db == 'protein' else 'nt'}."}


# ---------------------------------------------------------------------------
# variants
# ---------------------------------------------------------------------------
_NO_CONDITION = {"not provided", "not specified", "see cases", ""}
_SIGNIFICANCE = {"pathogenic": "clinsig pathogenic", "likely_pathogenic": "clinsig likely pathogenic",
                 "uncertain": "clinsig vus", "likely_benign": "clinsig likely benign", "benign": "clinsig benign",
                 "conflicting": "clinsig has conflicts"}


def _clinvar_row(row: dict) -> dict:
    germline = row.get("germline_classification") or {}
    variation = (row.get("variation_set") or [{}])[0]
    place = next((p for p in variation.get("variation_loc") or [] if p.get("assembly_name") == "GRCh38"), {})
    conditions = list(dict.fromkeys(t.get("trait_name") for t in germline.get("trait_set") or []
                                    if str(t.get("trait_name") or "").lower() not in _NO_CONDITION))
    out = {
        "accession": row.get("accession"), "title": row.get("title"), "condition": conditions[0] if conditions else None,
        "other_conditions": conditions[1:6] or None, "classification": germline.get("description"),
        "review_status": germline.get("review_status"),
        "last_evaluated": str(germline.get("last_evaluated") or "")[:10] or None,
        "genes": [g.get("symbol") for g in row.get("genes") or []][:5], "protein_change": _plain(row.get("protein_change"), 80),
        "consequences": (row.get("molecular_consequence_list") or [])[:4], "variant_type": row.get("obj_type"),
        "grch38": f"{place.get('chr')}:{place.get('start')}-{place.get('stop')}" if place else None,
        "spdi": variation.get("canonical_spdi"),
        "oncogenicity": (row.get("oncogenicity_classification") or {}).get("description"),
        "url": f"https://www.ncbi.nlm.nih.gov/clinvar/variation/{row['uid']}/",
    }
    return {k: v for k, v in out.items() if v not in (None, "", [])}


def clinvar_search(ctx: ToolContext, args: dict) -> dict:
    gene, query = _text(args.get("gene"), 40), _text(args.get("query"), 300)
    if not gene and not query:
        raise ToolError("Pass gene (BRCA1) and/or query (an rsID, HGVS expression, protein change or condition).",
                        kind="invalid_args")
    terms = []
    if gene:
        terms.append(f"{_gene_symbol(args)}[gene]")
    if query:
        # HGVS contains characters Entrez treats as syntax; a quoted phrase is matched literally.
        terms.append(f'"{query}"' if re.search(r"[:>=]", query) and '"' not in query else f"({query})")
    significance = _text(args.get("significance"), 30).lower().replace(" ", "_")
    if significance:
        if significance not in _SIGNIFICANCE:
            raise ToolError(f"significance must be one of {', '.join(_SIGNIFICANCE)}.", kind="invalid_args")
        terms.append(f'"{_SIGNIFICANCE[significance]}"[Properties]')
    total, ids = _esearch("clinvar", " AND ".join(terms), _limit(args, 10, 40))
    rows = [_clinvar_row(r) for r in _esummary("clinvar", ids)]
    return {"ok": True, "total": total, "results": rows,
            "summary": f"{len(rows)} of {total} ClinVar variants" + (f" in {gene}" if gene else "")
                       + (f" for {query!r}" if query else "") + (f" ({significance.replace('_', ' ')})" if significance else "") + ".",
            "note": "Classifications are submitters' interpretations; weigh them by review_status. Not medical advice."}


_GNOMAD_VARIANT = """query($v:String!){variant(variantId:$v,dataset:gnomad_r4){variant_id rsids
 exome{ac an af} genome{ac an af} joint{ac an homozygote_count populations{id ac an}}}}"""
_POPULATIONS = {"afr": "African", "amr": "Admixed American", "asj": "Ashkenazi", "eas": "East Asian", "fin": "Finnish",
                "mid": "Middle Eastern", "nfe": "European (non-Finnish)", "sas": "South Asian", "ami": "Amish"}
_COMPLEMENT = str.maketrans("ACGT", "TGCA")


def _gnomad_frequency(variant_id: str) -> dict | None:
    try:
        row = _graphql(GNOMAD, _GNOMAD_VARIANT, {"v": variant_id}).get("variant")
    except ToolError as exc:
        return {"variant_id": variant_id, "note": "Not in gnomAD v4." if "not found" in str(exc).lower() else str(exc)}
    if not row:
        return {"variant_id": variant_id, "note": "Not in gnomAD v4."}
    joint = row.get("joint") or {}
    count, number = joint.get("ac"), joint.get("an")
    by_group = {_POPULATIONS[p["id"]]: _num(p["ac"] / p["an"]) for p in joint.get("populations") or []
                if p.get("id") in _POPULATIONS and p.get("an")}
    return {"variant_id": variant_id, "dataset": "gnomAD v4 (joint)", "allele_frequency": _num(count / number) if number else None,
            "allele_count": count, "allele_number": number, "homozygotes": joint.get("homozygote_count"),
            "by_population": by_group, "url": f"https://gnomad.broadinstitute.org/variant/{variant_id}?dataset=gnomad_r4"}


def variant_annotate(ctx: ToolContext, args: dict) -> dict:
    variant = re.sub(r"\s+", "", _text(args.get("variant"), 200))
    if not variant:
        raise ToolError('Parameter "variant" is required: rs699, NM_000546.6:c.743G>A, ENSP…:p.Arg248Gln or '
                        "17-7674220-C-T (GRCh38).", kind="invalid_args")
    position = re.match(r"^(?:chr)?([0-9]{1,2}|X|Y|MT?)[-:]([0-9]+)[-:]([ACGT]+)[->]([ACGT]+)$", variant, re.I)
    options = {"content-type": "application/json", "canonical": "1", "mane": "1", "hgvs": "1", "AlphaMissense": "1", "CADD": "1"}
    if position:
        chrom, start, ref, alt = position.group(1).upper(), int(position.group(2)), position.group(3).upper(), position.group(4).upper()
        path = f"region/{chrom}:{start}-{start + len(ref) - 1}/{alt}"
    elif re.match(r"^rs\d+$", variant, re.I):
        path = "id/" + variant.lower()
    elif ":" in variant:
        path = "hgvs/" + _q(variant)
    else:
        raise ToolError(f"{variant!r} is not an rsID, an HGVS expression or chromosome-position-ref-alt.", kind="invalid_args")
    try:
        data = _json(f"{ENSEMBL}/vep/human/{path}", options)
    except ToolError as exc:
        if "HTTP 400" in str(exc) or exc.kind == "not_found":
            raise ToolError(f"Ensembl VEP could not place {variant!r} on GRCh38. Check the transcript version and the "
                            "reference allele.", kind="not_found") from exc
        if "HTTP 500" in str(exc) and path.startswith("hgvs/"):
            raise ToolError(f"Ensembl VEP failed on {variant!r} (HTTP 500). It usually does when the reference allele does not "
                            "match the transcript; check it, or pass chromosome-position-ref-alt.", kind="unavailable") from exc
        raise
    if not isinstance(data, list) or not data:
        raise ToolError(f"Ensembl VEP has no answer for {variant!r}.", kind="not_found")
    entry = data[0]
    wanted = _text(args.get("gene"), 40).upper()
    rows = entry.get("transcript_consequences") or []
    if wanted:
        rows = [r for r in rows if str(r.get("gene_symbol") or "").upper() == wanted] or rows
    impact = {"HIGH": 0, "MODERATE": 1, "LOW": 2, "MODIFIER": 3}
    rows = sorted(rows, key=lambda r: (impact.get(r.get("impact"), 4), not r.get("mane_select"), not r.get("canonical")))
    consequences, seen = [], set()
    for row in rows:
        # One transcript (MANE first) per gene and allele; the other transcripts rarely add information.
        mark = (row.get("gene_symbol") or row.get("gene_id"), row.get("variant_allele"))
        if mark in seen:
            continue
        seen.add(mark)
        missense = row.get("alphamissense") or {}
        consequences.append({k: v for k, v in {
            "gene": row.get("gene_symbol"), "gene_id": row.get("gene_id"), "allele": row.get("variant_allele"),
            "transcript": row.get("mane_select") or row.get("transcript_id"), "mane": bool(row.get("mane_select")) or None,
            "consequence": row.get("consequence_terms"), "impact": row.get("impact"), "hgvsc": row.get("hgvsc"),
            "hgvsp": row.get("hgvsp"), "protein_position": row.get("protein_start"), "amino_acids": row.get("amino_acids"),
            "sift": row.get("sift_prediction"), "sift_score": row.get("sift_score"), "polyphen": row.get("polyphen_prediction"),
            "polyphen_score": row.get("polyphen_score"), "cadd_phred": row.get("cadd_phred"),
            "alphamissense": missense.get("am_pathogenicity"), "alphamissense_class": missense.get("am_class"),
        }.items() if v not in (None, "", [])})
        if len(consequences) >= 6:
            break
    known = entry.get("colocated_variants") or []
    clinical = list(dict.fromkeys(term for k in known for term in k.get("clin_sig") or []))
    where = f"{entry.get('seq_region_name')}:{entry.get('start')}-{entry.get('end')}"
    result = {
        "ok": True, "variant": variant, "assembly": entry.get("assembly_name"), "location": where,
        "alleles": entry.get("allele_string"), "strand": entry.get("strand"),
        "most_severe": entry.get("most_severe_consequence"), "consequences": consequences,
        "known_ids": [k.get("id") for k in known if k.get("id")][:8], "clinvar_significance": clinical,
        "pmids": list(dict.fromkeys(str(p) for k in known for p in k.get("pubmed") or []))[:10],
    }
    alleles = str(entry.get("allele_string") or "").split("/")
    if position:
        variant_id = f"{chrom}-{start}-{ref}-{alt}"
    elif len(alleles) == 2 and all(re.fullmatch("[ACGT]", a) for a in alleles):
        if entry.get("strand") == -1:
            alleles = [a.translate(_COMPLEMENT) for a in alleles]
        variant_id = f"{entry.get('seq_region_name')}-{entry.get('start')}-{alleles[0]}-{alleles[1]}"
    else:
        variant_id = ""  # several alternative alleles or an indel without its anchor base
    if variant_id and args.get("frequency", True):
        result["gnomad"] = _gnomad_frequency(variant_id)
    elif len(alleles) > 2:
        result["note"] = ("Several alternative alleles; for a gnomAD frequency pass one as chromosome-position-ref-alt "
                          f"(location {where}).")
    main = consequences[0] if consequences else {}
    frequency = (result.get("gnomad") or {}).get("allele_frequency")
    result["summary"] = (f"{variant}: {str(result['most_severe']).replace('_', ' ')}"
                         + (f" in {main['gene']}" if main.get("gene") else "")
                         + (f" ({main['hgvsp'].split(':')[-1]})" if main.get("hgvsp") else "")
                         + (f"; gnomAD frequency {frequency:g}" if frequency is not None else "")
                         + (f"; ClinVar: {', '.join(clinical[:3]).replace('_', ' ')}" if clinical else "") + ".")
    return result


def gwas_associations(ctx: ToolContext, args: dict) -> dict:
    params: dict[str, str] = {}
    if _text(args.get("gene"), 40):
        params["mapped_gene"] = _gene_symbol(args)
    if _text(args.get("variant"), 30):
        params["rs_id"] = _text(args.get("variant"), 30).lower()
    trait = _text(args.get("trait"), 120)
    if trait:
        params["efo_id" if re.match(r"^[A-Z]+_\d+$", trait) else "efo_trait"] = trait
    if not params:
        raise ToolError("Pass gene, variant (rsID) and/or trait (the exact trait name, e.g. type 2 diabetes mellitus, or "
                        "an EFO/MONDO id).", kind="invalid_args")
    asked = ", ".join(params.values())
    params.update({"size": str(_limit(args, 15, 50)), "sort": "p_value", "direction": "asc"})
    data = _json(GWAS, params)
    rows = []
    for item in (data.get("_embedded") or {}).get("associations") or []:
        mantissa, exponent = item.get("pvalue_mantissa"), item.get("pvalue_exponent")
        rows.append({k: v for k, v in {
            "variant_allele": item.get("snp_effect_allele"), "genes": item.get("mapped_genes"),
            "trait": [t.get("efo_trait") for t in item.get("efo_traits") or []], "reported_trait": item.get("reported_trait"),
            # p_value underflows to 0 for the strongest hits; mantissa and exponent do not.
            "p_value": f"{mantissa}e{exponent}" if mantissa is not None and exponent is not None else item.get("p_value"),
            "odds_ratio": item.get("or_value") if item.get("or_value") not in ("-", None) else None,
            "beta": item.get("beta") if item.get("beta") not in ("-", None) else None,
            "ci": item.get("range") if item.get("range") not in ("-", None) else None,
            "risk_allele_frequency": item.get("risk_frequency") if item.get("risk_frequency") != "NR" else None,
            "location": item.get("locations"), "study": item.get("accession_id"), "pmid": item.get("pubmed_id"),
            "first_author": item.get("first_author"),
        }.items() if v not in (None, "", [])})
    total = (data.get("page") or {}).get("totalElements", len(rows))
    out = {"ok": True, "total": total, "associations": rows,
           "summary": f"{len(rows)} of {total} GWAS Catalog associations for {asked}, smallest p-value first."}
    if not rows and trait:
        out["hint"] = "Trait names must match the catalogue's (EFO) label exactly; search by gene to see the labels used."
    return out


# ---------------------------------------------------------------------------
# genes: expression and constraint
# ---------------------------------------------------------------------------
_HPA_FIELDS = {
    "protein_class": "Protein class", "subcellular_location": "Subcellular location",
    "secretome_location": "Secretome location", "tissue_specificity": "RNA tissue specificity",
    "tissue_distribution": "RNA tissue distribution", "tissue_enriched_nTPM": "RNA tissue specific nTPM",
    "cell_type_specificity": "RNA single cell type specificity",
    "cell_type_enriched_nCPM": "RNA single cell type specific nCPM", "cancer_specificity": "RNA cancer specificity",
    "blood_cell_specificity": "RNA blood cell specificity", "disease_involvement": "Disease involvement",
    "antibodies": "Antibody",
}


def gene_expression(ctx: ToolContext, args: dict) -> dict:
    asked = _gene_symbol(args)
    top = _limit(args, 15, 54)
    errors: dict[str, str] = {}
    try:
        # GTEx stores versioned ids; its own gene lookup gives the version of the dataset's annotation.
        found = _json(f"{GTEX}/reference/gene", {"geneId": asked.split(".")[0] if asked.upper().startswith("ENSG") else asked,
                                                 "gencodeVersion": "v26", "genomeBuild": "GRCh38/hg38"}).get("data") or []
    except ToolError as exc:
        found, errors["gtex"] = [], str(exc)
    gene = ({"id": found[0]["gencodeId"].split(".")[0], "symbol": found[0].get("geneSymbol") or asked} if found
            else _ensembl_gene(asked))
    out = {"ok": True, "gene": gene["symbol"], "ensembl_id": gene["id"], "errors": errors}
    try:
        atlas = _json(f"{HPA}/{_q(gene['id'])}.json")
        out["protein_atlas"] = {k: atlas.get(f) for k, f in _HPA_FIELDS.items() if atlas.get(f)}
        out["protein_atlas"]["url"] = f"{HPA}/{gene['id']}"
    except ToolError as exc:
        out["errors"]["protein_atlas"] = str(exc)
    try:
        if found:
            data = _json(f"{GTEX}/expression/medianGeneExpression", {"gencodeId": found[0]["gencodeId"],
                                                                     "datasetId": "gtex_v8"}).get("data") or []
            tissues = sorted(data, key=lambda r: r.get("median") or 0, reverse=True)
            out["gtex"] = {"dataset": "GTEx v8, median TPM", "tissues": {
                str(r["tissueSiteDetailId"]).replace("_", " "): _num(r.get("median"), 3) for r in tissues[:top]},
                "tissue_count": len(tissues), "url": f"https://gtexportal.org/home/gene/{gene['symbol']}"}
    except ToolError as exc:
        out["errors"]["gtex"] = str(exc)
    if not out["errors"]:
        out.pop("errors")
    if "protein_atlas" not in out and "gtex" not in out:
        raise ToolError("Neither the Human Protein Atlas nor GTEx answered: " + "; ".join(out["errors"].values()),
                        kind="unavailable")
    highest = next(iter(out.get("gtex", {}).get("tissues", {}).items()), None)
    out["summary"] = (f"{gene['symbol']}: {out.get('protein_atlas', {}).get('tissue_specificity') or 'expression'}"
                      + (f"; highest in GTEx {highest[0]} ({highest[1]:g} TPM)" if highest else "") + ".")
    return out


_GNOMAD_GENE = """query($g:String!){gene(gene_symbol:$g,reference_genome:GRCh38){gene_id symbol name canonical_transcript_id
 gnomad_constraint{exp_lof obs_lof oe_lof oe_lof_lower oe_lof_upper pli oe_mis oe_mis_upper mis_z syn_z flags}}}"""


def gene_constraint(ctx: ToolContext, args: dict) -> dict:
    symbol = _gene_symbol(args).upper()
    gene = _graphql(GNOMAD, _GNOMAD_GENE, {"g": symbol}).get("gene")
    if not gene:
        raise ToolError(f"gnomAD has no gene {symbol}.", kind="not_found")
    raw = gene.get("gnomad_constraint")
    if not raw:
        return {"ok": True, "gene": symbol, "constraint": None, "summary": f"gnomAD has no constraint metrics for {symbol}."}
    constraint = {"pLI": _num(raw.get("pli")), "LOEUF": _num(raw.get("oe_lof_upper")), "lof_observed": raw.get("obs_lof"),
                  "lof_expected": _num(raw.get("exp_lof")), "lof_oe": _num(raw.get("oe_lof")),
                  "missense_z": _num(raw.get("mis_z")), "missense_oe": _num(raw.get("oe_mis")),
                  "synonymous_z": _num(raw.get("syn_z")), "flags": raw.get("flags") or None}
    loeuf = constraint["LOEUF"]
    verdict = "no LOEUF" if loeuf is None else ("strongly constrained" if loeuf < 0.6 else "not strongly constrained")
    return {"ok": True, "gene": symbol, "gene_id": gene.get("gene_id"), "name": gene.get("name"),
            "transcript": gene.get("canonical_transcript_id"), "constraint": constraint,
            "url": f"https://gnomad.broadinstitute.org/gene/{gene.get('gene_id')}?dataset=gnomad_r4",
            "summary": f"{symbol}: LOEUF {loeuf}, pLI {constraint['pLI']}, missense Z {constraint['missense_z']} "
                       f"({verdict} against loss of function; gnomAD v4 suggests LOEUF < 0.6)."}


# ---------------------------------------------------------------------------
# pathways, function and domains
# ---------------------------------------------------------------------------
def reactome_lookup(ctx: ToolContext, args: dict) -> dict:
    limit = _limit(args, 15, 60)
    species = _text(args.get("species"), 60) or "Homo sapiens"
    if _text(args.get("protein"), 60):
        accession, label = _accession(args.get("protein"))
        try:
            data = _json(f"{REACTOME}/data/mapping/UniProt/{_q(accession)}/pathways", {"species": species})
        except ToolError as exc:
            if exc.kind != "not_found":
                raise
            data = []
        rows = [{"id": p.get("stId"), "name": p.get("displayName"), "disease": p.get("isInDisease") or None,
                 "url": f"https://reactome.org/content/detail/{p.get('stId')}"} for p in data]
        return {"ok": True, "total": len(rows), "results": rows[:limit], "protein": accession,
                "summary": f"{len(rows)} Reactome pathways contain {label}."}
    query = _text(args.get("query"), 200)
    if not query:
        raise ToolError("Pass query (a pathway or process) or protein (gene symbol or UniProt accession).", kind="invalid_args")
    try:
        data = _json(f"{REACTOME}/search/query", {"query": query, "species": species, "types": "Pathway", "cluster": "true",
                                                  "rows": str(limit)})
    except ToolError as exc:
        if exc.kind != "not_found":
            raise
        data = {}
    rows = [{"id": e.get("stId"), "name": _plain(e.get("name"), 200), "about": _plain(e.get("summation"), 350),
             "url": f"https://reactome.org/content/detail/{e.get('stId')}"}
            for group in data.get("results") or [] for e in group.get("entries") or []][:limit]
    total = data.get("numberOfMatches") or len(rows)
    return {"ok": True, "total": total, "results": rows, "summary": f"{len(rows)} of {total} Reactome pathways for {query!r}."}


_KEGG_DBS = ("pathway", "module", "compound", "drug", "disease", "enzyme", "reaction", "ko")
_KEGG_ID = re.compile(r"^(?:[a-z]{2,4}\d{5}|[CDGHKMR]\d{5}|[a-z]{3,4}:[\w.-]+|ec:[\d.-]+)$")


def _kegg_lines(path: str) -> list[list[str]]:
    try:
        text = _fetch(f"{KEGG}/{path}", accept="text/plain")
    except ToolError as exc:
        if exc.kind == "not_found":
            return []
        raise
    return [line.split("\t") for line in text.splitlines() if line.strip()]


def kegg_lookup(ctx: ToolContext, args: dict) -> dict:
    note = "KEGG's API is for academic use; other use needs a KEGG licence."
    limit = _limit(args, 20, 60)
    gene = _text(args.get("gene"), 40)
    if gene:
        org = (_text(args.get("organism"), 6) or "hsa").lower()
        if not re.match(r"^[a-z]{3,4}$", org):
            raise ToolError("organism is a KEGG code such as hsa, mmu, rno, sce or eco.", kind="invalid_args")
        symbol = _gene_symbol(args).upper()
        hit = next((row for row in _kegg_lines(f"find/{org}/{_q(symbol)}") if len(row) > 1 and symbol in
                    [n.strip().upper() for n in row[-1].split(";")[0].split(",")]), None)
        if not hit:
            raise ToolError(f"KEGG has no gene {symbol} in {org}.", kind="not_found")
        ids = {row[1].replace("path:", "") for row in _kegg_lines(f"link/pathway/{hit[0]}") if len(row) > 1}
        names = {row[0].replace("path:", ""): row[1] for row in _kegg_lines(f"list/pathway/{org}") if len(row) > 1} if ids else {}
        rows = [{"id": i, "name": names.get(i, i).rpartition(" - ")[0] or names.get(i, i),
                 "url": f"https://www.kegg.jp/pathway/{i}"} for i in sorted(ids)]
        return {"ok": True, "gene": hit[0], "total": len(rows), "results": rows[:limit], "note": note,
                "summary": f"{len(rows)} KEGG pathways contain {symbol} ({hit[0]})."}
    query = _text(args.get("query"), 200)
    if not query:
        raise ToolError("Pass query (words, or a KEGG id such as hsa04210, C00031, D01441) or gene.", kind="invalid_args")
    if _KEGG_ID.match(query):
        try:
            text = _fetch(f"{KEGG}/get/{_q(query)}", accept="text/plain")
        except ToolError as exc:
            if exc.kind == "not_found" or "HTTP 400" in str(exc):
                raise ToolError(f"KEGG has no entry {query}.", kind="not_found") from exc
            raise
        name = re.search(r"^NAME\s+(.+?);?$", text, re.M)
        return {"ok": True, "id": query, "name": name.group(1).strip() if name else query, "text": text[:12000],
                "truncated": len(text) > 12000, "url": f"https://www.kegg.jp/entry/{query}", "note": note,
                "summary": f"KEGG {query}: {name.group(1).strip() if name else 'entry'}."}
    db = _text(args.get("database"), 20).lower() or "pathway"
    if db not in _KEGG_DBS:
        raise ToolError(f"database must be one of {', '.join(_KEGG_DBS)}.", kind="invalid_args")
    rows = [{"id": row[0].split(":")[-1], "name": row[1], "url": f"https://www.kegg.jp/entry/{row[0].split(':')[-1]}"}
            for row in _kegg_lines(f"find/{db}/{_q(query)}") if len(row) > 1]
    return {"ok": True, "total": len(rows), "results": rows[:limit], "note": note,
            "summary": f"{min(len(rows), limit)} of {len(rows)} KEGG {db} entries for {query!r}."}


_ASPECTS = {"process": "biological_process", "function": "molecular_function", "component": "cellular_component"}


def go_annotations(ctx: ToolContext, args: dict) -> dict:
    accession, label = _accession(args.get("protein"), _taxon(args.get("species")))
    params = {"geneProductId": accession, "limit": "200", "includeFields": "goName"}
    aspect = _text(args.get("aspect"), 20).lower()
    if aspect:
        if aspect not in _ASPECTS:
            raise ToolError("aspect must be process, function or component.", kind="invalid_args")
        params["aspect"] = _ASPECTS[aspect]
    electronic = bool(args.get("include_electronic"))
    terms: dict[str, dict] = {}
    total = seen = 0
    for page in range(1, 6):
        data = _json(QUICKGO, {**params, "page": str(page)})
        total, rows = data.get("numberOfHits") or 0, data.get("results") or []
        seen += len(rows)
        for row in rows:
            if (row.get("goEvidence") == "IEA" and not electronic) or str(row.get("qualifier") or "").startswith("NOT"):
                continue
            term = terms.setdefault(row["goId"], {"id": row["goId"], "name": row.get("goName"), "aspect": row.get("goAspect"),
                                                  "evidence": set(), "references": set()})
            term["evidence"].add(row.get("goEvidence"))
            if str(row.get("reference") or "").startswith("PMID"):
                term["references"].add(row["reference"])
        if not rows or seen >= total:
            break
    ranked = sorted(terms.values(), key=lambda t: (-len(t["references"]), t["id"]))
    limit = _limit(args, 40, 150)
    rows = [{"id": t["id"], "name": t["name"], "aspect": t["aspect"], "evidence": sorted(e for e in t["evidence"] if e),
             "references": sorted(t["references"])[:4], "reference_count": len(t["references"])} for t in ranked[:limit]]
    out = {"ok": True, "protein": accession, "total_terms": len(ranked), "terms": rows,
           "summary": f"{len(rows)} of {len(ranked)} GO terms of {label}, best documented first"
                      + ("" if electronic else " (without electronic annotations)") + ".",
           "url": f"https://www.ebi.ac.uk/QuickGO/annotations?geneProductId={accession}"}
    if seen < total:
        out["note"] = f"Read {seen} of {total} annotations; pass aspect to narrow them."
    return out


def protein_domains(ctx: ToolContext, args: dict) -> dict:
    accession, label = _accession(args.get("protein"), _taxon(args.get("species")))
    try:
        data = _json(f"{INTERPRO}/{accession}/", {"page_size": "200"})
    except ToolError as exc:
        if exc.kind != "not_found":
            raise
        data = {}
    rows, length = [], None
    for item in (data or {}).get("results") or []:
        meta = item.get("metadata") or {}
        protein = (item.get("proteins") or [{}])[0]
        length = protein.get("protein_length") or length
        places = [f"{f['start']}-{f['end']}" for place in protein.get("entry_protein_locations") or []
                  for f in place.get("fragments") or [] if f.get("start")]
        rows.append({"accession": meta.get("accession"), "name": meta.get("name"), "type": meta.get("type"),
                     "source": meta.get("source_database"), "integrated_in": meta.get("integrated"), "residues": places[:12]})
    if not args.get("all_signatures"):
        # InterPro's integrated entries plus member signatures InterPro has not integrated.
        rows = [r for r in rows if r["source"] == "interpro" or not r["integrated_in"]]
    order = {"domain": 0, "repeat": 1, "active_site": 2, "binding_site": 2, "conserved_site": 2, "family": 3}
    rows.sort(key=lambda r: (order.get(r["type"], 4), int(r["residues"][0].split("-")[0]) if r["residues"] else 0))
    domains = [r for r in rows if r["type"] == "domain"]
    return {"ok": True, "protein": accession, "length": length, "entries": rows[:80],
            "url": f"https://www.ebi.ac.uk/interpro/protein/UniProt/{accession}/",
            "summary": f"{label}: {len(rows)} InterPro entries, {len(domains)} domains"
                       + (": " + "; ".join(f"{d['name']} ({', '.join(d['residues'][:3])})" for d in domains[:4]) if domains else "") + "."}


# ---------------------------------------------------------------------------
# targets, drugs and trials
# ---------------------------------------------------------------------------
_OT_SEARCH = """query($q:String!,$e:[String!]){search(queryString:$q,entityNames:$e,page:{index:0,size:5}){
 hits{id name entity description}}}"""
_OT_TARGET = """query($i:String!,$n:Int!){target(ensemblId:$i){id approvedSymbol approvedName biotype
 tractability{modality label value}
 associatedDiseases(page:{index:0,size:$n}){count rows{score disease{id name} datatypeScores{id score}}}
 drugAndClinicalCandidates{count rows{maxClinicalStage drug{id name drugType} diseases{disease{id name}}}}}}"""
_OT_DISEASE = """query($i:String!,$n:Int!){disease(efoId:$i){id name description
 associatedTargets(page:{index:0,size:$n}){count rows{score target{id approvedSymbol approvedName} datatypeScores{id score}}}}}"""
_STAGES = ("APPROVAL", "PHASE_4", "PHASE_3", "PHASE_2_3", "PHASE_2", "PHASE_1_2", "PHASE_1", "EARLY_PHASE_1")


def _ot_find(query: str, entity: str) -> dict:
    hits = (_graphql(OPENTARGETS, _OT_SEARCH, {"q": query, "e": [entity]}).get("search") or {}).get("hits") or []
    if not hits:
        raise ToolError(f"Open Targets has no {entity} for {query!r}.", kind="not_found")
    return next((h for h in hits if str(h.get("name")).lower() == query.lower()), hits[0])


def opentargets_search(ctx: ToolContext, args: dict) -> dict:
    limit = _limit(args, 15, 50)
    gene, disease = _text(args.get("gene"), 60), _text(args.get("disease"), 160)
    if not gene and not disease:
        raise ToolError("Pass gene (diseases and drugs of a target) or disease (its targets), by name or id.", kind="invalid_args")

    def scores(row: dict) -> dict:
        return {s["id"]: _num(s["score"], 3) for s in row.get("datatypeScores") or []}

    if gene:
        ident = gene.upper() if re.match(r"^ENSG\d{11}$", gene, re.I) else _ot_find(gene, "target")["id"]
        data = _graphql(OPENTARGETS, _OT_TARGET, {"i": ident, "n": limit}).get("target")
        if not data:
            raise ToolError(f"Open Targets has no target {gene!r}.", kind="not_found")
        linked = data.get("associatedDiseases") or {}
        rows = [{"disease": (r.get("disease") or {}).get("name"), "disease_id": (r.get("disease") or {}).get("id"),
                 "score": _num(r.get("score"), 3), "evidence": scores(r)} for r in linked.get("rows") or []]
        if disease:
            rows = [r for r in rows if disease.lower() in str(r["disease"]).lower() or disease == r["disease_id"]]
        candidates = data.get("drugAndClinicalCandidates") or {}

        def stage(row: dict) -> int:
            value = row.get("maxClinicalStage")
            return _STAGES.index(value) if value in _STAGES else len(_STAGES)

        drugs = [{"drug": (d.get("drug") or {}).get("name"), "chembl_id": (d.get("drug") or {}).get("id"),
                  "type": (d.get("drug") or {}).get("drugType"), "stage": d.get("maxClinicalStage"),
                  "diseases": list(dict.fromkeys(x["disease"].get("name") for x in d.get("diseases") or []
                                                 if x.get("disease")))[:4]}
                 for d in sorted(candidates.get("rows") or [], key=stage)[:limit]]
        tractable: dict[str, list[str]] = {}
        for item in data.get("tractability") or []:
            if item.get("value"):
                tractable.setdefault(item["modality"], []).append(item["label"])
        return {"ok": True, "target": {"id": data["id"], "symbol": data.get("approvedSymbol"), "name": data.get("approvedName")},
                "results": rows, "disease_count": linked.get("count"), "drugs": drugs, "drug_count": candidates.get("count"),
                "tractability": tractable, "url": f"https://platform.opentargets.org/target/{data['id']}",
                "summary": f"{data.get('approvedSymbol')}: {linked.get('count')} associated diseases, "
                           f"{candidates.get('count') or 0} drugs and clinical candidates in Open Targets."}
    ident = disease if re.match(r"^[A-Za-z]+_\w+$", disease) else _ot_find(disease, "disease")["id"]
    data = _graphql(OPENTARGETS, _OT_DISEASE, {"i": ident, "n": limit}).get("disease")
    if not data:
        raise ToolError(f"Open Targets has no disease {disease!r}.", kind="not_found")
    linked = data.get("associatedTargets") or {}
    targets = [{"symbol": (r.get("target") or {}).get("approvedSymbol"), "id": (r.get("target") or {}).get("id"),
                "target_name": (r.get("target") or {}).get("approvedName"), "score": _num(r.get("score"), 3),
                "evidence": scores(r)} for r in linked.get("rows") or []]
    return {"ok": True, "results": [{"disease": data["name"], "disease_id": data["id"], "about": _plain(data.get("description"), 500)}],
            "targets": targets, "target_count": linked.get("count"), "url": f"https://platform.opentargets.org/disease/{data['id']}",
            "summary": f"{data['name']} ({data['id']}): {linked.get('count')} associated targets, "
                       f"top {', '.join(str(t['symbol']) for t in targets[:5])}."}


def clinical_trials(ctx: ToolContext, args: dict) -> dict:
    ident = _text(args.get("nct_id"), 20).upper()
    if ident:
        if not re.match(r"^NCT\d{8}$", ident):
            raise ToolError("nct_id looks like NCT04409223.", kind="invalid_args")
        studies, total = [_json(f"{TRIALS}/{ident}")], 1
    else:
        params = {"pageSize": str(_limit(args, 10, 50)), "countTotal": "true"}
        for name, field in (("query", "query.term"), ("condition", "query.cond"), ("intervention", "query.intr")):
            if _text(args.get(name), 300):
                params[field] = _text(args.get(name), 300)
        if len(params) == 2:
            raise ToolError("Pass condition, intervention, query or nct_id.", kind="invalid_args")
        status = [s.upper().replace(" ", "_") for s in _list(args.get("status"))]
        if status:
            params["filter.overallStatus"] = "|".join(status)
        phase = re.sub(r"\D", "", str(args.get("phase") or ""))[:1]
        if phase:
            params["filter.advanced"] = f"AREA[Phase]PHASE{phase}"
        data = _json(TRIALS, params)
        studies, total = data.get("studies") or [], data.get("totalCount") or 0
    rows = []
    for study in studies:
        p = study.get("protocolSection") or {}
        design, arms = p.get("designModule") or {}, p.get("armsInterventionsModule") or {}
        nct = (p.get("identificationModule") or {}).get("nctId")
        row = {
            "nct_id": nct, "title": (p.get("identificationModule") or {}).get("briefTitle"),
            "status": (p.get("statusModule") or {}).get("overallStatus"), "phases": design.get("phases"),
            "conditions": ((p.get("conditionsModule") or {}).get("conditions") or [])[:5],
            "interventions": [i.get("name") for i in arms.get("interventions") or []][:6],
            "sponsor": ((p.get("sponsorCollaboratorsModule") or {}).get("leadSponsor") or {}).get("name"),
            "enrollment": (design.get("enrollmentInfo") or {}).get("count"),
            "start": ((p.get("statusModule") or {}).get("startDateStruct") or {}).get("date"),
            "primary_outcomes": [_plain(o.get("measure"), 160) for o in (p.get("outcomesModule") or {}).get("primaryOutcomes") or []][:3],
            "has_results": study.get("hasResults"), "url": f"https://clinicaltrials.gov/study/{nct}",
        }
        if ident:
            row["brief_summary"] = _plain((p.get("descriptionModule") or {}).get("briefSummary"), 3000)
            row["eligibility"] = _plain((p.get("eligibilityModule") or {}).get("eligibilityCriteria"), 3000)
            row["why_stopped"] = (p.get("statusModule") or {}).get("whyStopped")
        rows.append({k: v for k, v in row.items() if v not in (None, "", [])})
    return {"ok": True, "total": total, "trials": rows,
            "summary": (f"{ident}: {rows[0].get('title')} ({rows[0].get('status')})." if ident else
                        f"{len(rows)} of {total} trials on ClinicalTrials.gov.")}


_LABEL_SECTIONS = {"indications": "indications_and_usage", "mechanism": "mechanism_of_action", "boxed_warning": "boxed_warning",
                   "contraindications": "contraindications", "warnings": "warnings_and_cautions", "dosage": "dosage_and_administration",
                   "adverse_reactions": "adverse_reactions", "interactions": "drug_interactions", "pharmacokinetics": "pharmacokinetics",
                   "pregnancy": "pregnancy"}


def drug_label(ctx: ToolContext, args: dict) -> dict:
    drug = re.sub(r'["\\:()\[\]]', " ", _text(args.get("drug"), 120)).strip()
    if not drug:
        raise ToolError('Parameter "drug" is required (generic or brand name).', kind="invalid_args")
    sections = [s for s in _list(args.get("sections"))] or ["indications", "mechanism", "boxed_warning", "warnings", "interactions"]
    bad = [s for s in sections if s not in _LABEL_SECTIONS]
    if bad:
        raise ToolError(f"Unknown section(s) {bad}. Choose from {', '.join(_LABEL_SECTIONS)}.", kind="invalid_args")
    try:
        data = _json(f"{OPENFDA}/label.json", {"search": f'openfda.generic_name:"{drug}" openfda.brand_name:"{drug}"', "limit": "5"})
    except ToolError as exc:
        if exc.kind != "not_found":
            raise
        raise ToolError(f"openFDA has no label for {drug!r}.", kind="not_found") from exc
    labels = data.get("results") or []

    def preference(item: dict) -> tuple:
        # The single-ingredient product before combinations, then one whose label names the drug class.
        known = item.get("openfda") or {}
        return len(str((known.get("generic_name") or [""])[0]).split(",")), not known.get("pharm_class_epc")

    label = min(labels, key=preference)
    info = label.get("openfda") or {}
    out = {"ok": True, "drug": drug, "generic_name": (info.get("generic_name") or [None])[0],
           "brand_name": (info.get("brand_name") or [None])[0], "manufacturer": (info.get("manufacturer_name") or [None])[0],
           "class": info.get("pharm_class_epc"), "mechanism_class": info.get("pharm_class_moa"), "route": info.get("route"),
           "label_date": label.get("effective_time"),
           "sections": {s: _plain(" ".join(label[_LABEL_SECTIONS[s]]), 2500) for s in sections if label.get(_LABEL_SECTIONS[s])},
           "url": f"https://dailymed.nlm.nih.gov/dailymed/drugInfo.cfm?setid={label.get('set_id')}"}
    if args.get("adverse_events", True):
        try:
            events = _json(f"{OPENFDA}/event.json", {"search": f'patient.drug.openfda.generic_name:"{out["generic_name"] or drug}"',
                                                     "count": "patient.reaction.reactionmeddrapt.exact", "limit": "15"})
            out["reported_events"] = {e["term"].capitalize(): e["count"] for e in events.get("results") or []}
            out["note"] = ("reported_events counts spontaneous reports that mention the drug. It shows neither causation nor "
                           "frequency. Not medical advice.")
        except ToolError:
            pass
    out["summary"] = f"FDA label of {out['generic_name'] or drug} ({data.get('meta', {}).get('results', {}).get('total')} labels)."
    return out


def bindingdb_ligands(ctx: ToolContext, args: dict) -> dict:
    accession, label = _accession(args.get("protein"), _taxon(args.get("species")))
    cutoff = max(0.001, min(_float(args.get("cutoff_nM"), default=100.0) or 100.0, 100000.0))
    text = _fetch(f"{BINDINGDB}?" + urllib.parse.urlencode({"uniprot": accession, "cutoff": f"{cutoff:g}",
                                                            "response": "application/json"}))
    data = _parse(text) if text.strip() else {}
    found = next(iter(data.values()), {}) if isinstance(data, dict) else {}
    rows = (found or {}).get("affinities") or [] if isinstance(found, dict) else []
    if isinstance(rows, dict):
        rows = [rows]
    kind = _text(args.get("type"), 8).lower()
    best: dict[str, dict] = {}
    for row in rows:
        value = re.sub(r"[^\d.eE+-]", "", str(row.get("affinity") or ""))
        if not value or (kind and str(row.get("affinity_type") or "").lower() != kind):
            continue
        item = {"bindingdb_id": row.get("monomerid"), "smiles": row.get("smile"), "type": row.get("affinity_type"),
                "affinity_nM": _num(value), "relation": ">" if ">" in str(row.get("affinity")) else ("<" if "<" in str(row.get("affinity")) else None),
                "pmid": row.get("pmid") or None, "doi": row.get("doi") or None}
        mark = str(item["bindingdb_id"])
        if item["affinity_nM"] is not None and (mark not in best or item["affinity_nM"] < best[mark]["affinity_nM"]):
            best[mark] = {k: v for k, v in item.items() if v is not None}
    ranked = sorted(best.values(), key=lambda r: r["affinity_nM"])
    limit = _limit(args, 20, 100)
    return {"ok": True, "protein": accession, "cutoff_nM": cutoff, "total_ligands": len(ranked), "ligands": ranked[:limit],
            "url": f"https://www.bindingdb.org/rwd/uniprot/{accession}",
            "summary": f"{min(limit, len(ranked))} of {len(ranked)} BindingDB ligands of {label} at {cutoff:g} nM or better, "
                       "strongest first (best value per ligand)."}


# ---------------------------------------------------------------------------
# services that need a key
# ---------------------------------------------------------------------------
def _need_key(service_id: str) -> None:
    if not service_keys.key(service_id):
        label = service_keys.SERVICES[service_id].label
        raise ToolError(f"{label} only answers with a key, and none is set. {service_keys.missing(service_id)}", kind="unavailable")


def biogrid_interactions(ctx: ToolContext, args: dict) -> dict:
    genes = list(dict.fromkeys(g for g in _list(args.get("genes")) if _GENE.match(g)))[:20]
    if not genes:
        raise ToolError("Pass genes: one or more gene symbols.", kind="invalid_args")
    _need_key("biogrid")
    taxon, limit = _taxon(args.get("species")), _limit(args, 30, 200)
    params = {"geneList": "|".join(genes), "searchNames": "true", "taxId": str(taxon), "format": "json", "max": "5000",
              "interSpeciesExcluded": "true", "selfInteractionsExcluded": "true",
              "includeInteractors": "false" if len(genes) > 1 and not args.get("partners") else "true"}
    data = _json(BIOGRID, params)
    kind = _text(args.get("evidence"), 10).lower()
    pairs: dict[tuple, dict] = {}
    for row in data.values() if isinstance(data, dict) else []:
        if not isinstance(row, dict) or (kind in ("physical", "genetic") and str(row.get("EXPERIMENTAL_SYSTEM_TYPE")).lower() != kind):
            continue
        ends = tuple(sorted((str(row.get("OFFICIAL_SYMBOL_A")), str(row.get("OFFICIAL_SYMBOL_B")))))
        pair = pairs.setdefault(ends, {"a": ends[0], "b": ends[1], "systems": set(), "pmids": set(), "low_throughput": False})
        pair["systems"].add(row.get("EXPERIMENTAL_SYSTEM"))
        pair["pmids"].add(str(row.get("PUBMED_ID")))
        pair["low_throughput"] = pair["low_throughput"] or "Low" in str(row.get("THROUGHPUT"))
    ranked = sorted(pairs.values(), key=lambda p: (-len(p["pmids"]), -len(p["systems"]), p["a"], p["b"]))
    rows = [{"a": p["a"], "b": p["b"], "publications": len(p["pmids"]), "systems": sorted(s for s in p["systems"] if s),
             "pmids": sorted(p["pmids"])[:6], "low_throughput": p["low_throughput"]} for p in ranked[:limit]]
    out = {"ok": True, "total_pairs": len(ranked), "interactions": rows,
           "url": f"https://thebiogrid.org/search.php?search={_q(genes[0])}&organism={taxon}",
           "summary": f"{len(rows)} of {len(ranked)} BioGRID interaction pairs for {', '.join(genes[:5])}, most publications first."}
    if args.get("add_to_graph") and rows:
        from .db_tools import _graph_write

        nodes = {n: {"key": f"gene:{n}", "label": "Gene", "name": n} for r in rows for n in (r["a"], r["b"])}
        edges = [{"src": f"gene:{r['a']}", "dst": f"gene:{r['b']}", "rel": "INTERACTS_WITH",
                  "props": {"biogrid_systems": r["systems"], "publications": r["publications"]},
                  "evidence": "BioGRID: " + ", ".join(f"PMID:{p}" for p in r["pmids"][:3])} for r in rows]
        out["summary"] += _graph_write(ctx, args, list(nodes.values()), edges, "biogrid")
        out["graph_changed"] = True
    return out


def omim_search(ctx: ToolContext, args: dict) -> dict:
    query = _text(args.get("query"), 200)
    if not query:
        raise ToolError('Parameter "query" is required (a disorder, gene or MIM number).', kind="invalid_args")
    _need_key("omim")
    if re.match(r"^\d{6}$", query):
        data = _json(f"{OMIM}/entry", {"mimNumber": query, "include": "text,geneMap", "format": "json"})
        entries = [e.get("entry") or {} for e in ((data.get("omim") or {}).get("entryList") or [])]
        if not entries:
            raise ToolError(f"OMIM has no entry {query}.", kind="not_found")
        entry = entries[0]
        sections = {(s.get("textSection") or {}).get("textSectionTitle") or "Text":
                    _plain((s.get("textSection") or {}).get("textSectionContent"), 2500) for s in (entry.get("textSectionList") or [])[:8]}
        return {"ok": True, "mim": query, "title": (entry.get("titles") or {}).get("preferredTitle"), "sections": sections,
                "url": f"https://omim.org/entry/{query}", "summary": f"OMIM {query}: {(entry.get('titles') or {}).get('preferredTitle')}."}
    limit = _limit(args, 10, 20)
    data = _json(f"{OMIM}/entry/search", {"search": query, "limit": str(limit), "include": "geneMap", "format": "json"})
    found = (data.get("omim") or {}).get("searchResponse") or {}
    rows = []
    for item in found.get("entryList") or []:
        entry = item.get("entry") or {}
        phenotypes = [(p.get("phenotypeMap") or {}) for p in (entry.get("geneMap") or {}).get("phenotypeMapList") or []]
        rows.append({"mim": entry.get("mimNumber"), "title": (entry.get("titles") or {}).get("preferredTitle"),
                     "prefix": entry.get("prefix"), "phenotypes": [{"name": p.get("phenotype"), "inheritance": p.get("phenotypeInheritance"),
                                                                    "mim": p.get("phenotypeMimNumber")} for p in phenotypes[:8]],
                     "url": f"https://omim.org/entry/{entry.get('mimNumber')}"})
    return {"ok": True, "total": found.get("totalResults", len(rows)), "results": rows,
            "summary": f"{len(rows)} of {found.get('totalResults', len(rows))} OMIM entries for {query!r}."}


# ---------------------------------------------------------------------------
# catalogue
# ---------------------------------------------------------------------------
_PROTEIN = {"type": "string", "description": "UniProt accession (P04637) or gene symbol (TP53)"}
_SPECIES = {"type": "string", "description": "NCBI taxon id or human (default), mouse, rat, yeast, zebrafish, fly, worm"}
_LIMIT = {"type": "integer"}


def _spec(name, about, properties, required, handler, node):
    return ToolSpec(name, about, _schema(properties, required), handler, "Science", network=True, tags=(node,), parallel=True)


BIODB_SPECS = [
    _spec("ncbi_gene", "NCBI Gene record by symbol, alias, name or gene id: official symbol, function summary, aliases, "
          "location, MIM numbers.",
          {"gene": {"type": "string"}, "organism": {"type": "string", "description": "default human"}}, ["gene"], ncbi_gene, NODE_GENES),
    _spec("ncbi_search", "Search one NCBI Entrez database: " + "; ".join(f"{k} ({v})" for k, v in ENTREZ_DBS.items())
          + ". Query supports Entrez fields, e.g. 'melanoma AND \"Homo sapiens\"[Organism] AND gse[Entry Type]' in gds.",
          {"database": {"type": "string", "enum": list(ENTREZ_DBS)}, "query": {"type": "string"}, "limit": _LIMIT,
           "offset": {"type": "integer"}}, ["database", "query"], ncbi_search, NODE_GENES),
    _spec("ncbi_fetch", "Sequence from GenBank/RefSeq by accession (NM_, NP_, NC_ …), whole or a range (start, end; strand=minus "
          "for the reverse complement), as FASTA or the annotated GenBank record. At most 60,000 residues per call.",
          {"id": {"type": "string"}, "database": {"type": "string", "enum": ["protein", "nuccore"]}, "start": {"type": "integer"},
           "end": {"type": "integer"}, "strand": {"type": "string", "enum": ["plus", "minus"]},
           "format": {"type": "string", "enum": ["fasta", "genbank"]}}, ["id"], ncbi_fetch, NODE_GENES),
    _spec("gene_expression", "Where a human gene is expressed: Human Protein Atlas (tissue, cell-type and cancer specificity, "
          "subcellular location, protein class) and GTEx median TPM per tissue.",
          {"gene": {"type": "string"}, "limit": {"type": "integer", "description": "GTEx tissues to list (default 15)"}}, ["gene"],
          gene_expression, NODE_GENES),
    _spec("gene_constraint", "How intolerant a human gene is to mutation (gnomAD v4): LOEUF, pLI, observed/expected loss of "
          "function, missense Z.", {"gene": {"type": "string"}}, ["gene"], gene_constraint, NODE_GENES),
    _spec("clinvar_search", "Clinical variants from ClinVar by gene and/or query (rsID, HGVS, protein change, condition): "
          "classification, review status, conditions, GRCh38 position.",
          {"gene": {"type": "string"}, "query": {"type": "string"}, "significance": {"type": "string", "enum": list(_SIGNIFICANCE)},
           "limit": _LIMIT}, [], clinvar_search, NODE_VARIANTS),
    _spec("variant_annotate", "Annotate one human variant (rsID, HGVS, or GRCh38 chromosome-position-ref-alt such as "
          "17-7674220-C-T) with Ensembl VEP: consequence per gene, HGVS, SIFT, PolyPhen, CADD, AlphaMissense, ClinVar terms, and "
          "gnomAD v4 allele frequencies by population.",
          {"variant": {"type": "string"}, "gene": {"type": "string", "description": "only consequences in this gene"},
           "frequency": {"type": "boolean", "description": "look up gnomAD (default true)"}}, ["variant"], variant_annotate, NODE_VARIANTS),
    _spec("gwas_associations", "Genome-wide association hits from the GWAS Catalog for a gene, an rsID and/or a trait (exact EFO "
          "label or id): p-value, effect, study, PMID.",
          {"gene": {"type": "string"}, "variant": {"type": "string"}, "trait": {"type": "string"}, "limit": _LIMIT}, [],
          gwas_associations, NODE_VARIANTS),
    _spec("reactome_lookup", "Reactome pathways by words (query) or all pathways that contain a protein (protein).",
          {"query": {"type": "string"}, "protein": _PROTEIN, "species": {"type": "string", "description": "default Homo sapiens"},
           "limit": _LIMIT}, [], reactome_lookup, NODE_PATHWAYS),
    _spec("kegg_lookup", "KEGG: pathways of a gene (gene, organism code hsa/mmu/…), search a database by words (query + database) "
          "or read one entry by id (query=hsa04210, C00031, D01441). Academic use only.",
          {"query": {"type": "string"}, "gene": {"type": "string"}, "organism": {"type": "string"},
           "database": {"type": "string", "enum": list(_KEGG_DBS)}, "limit": _LIMIT}, [], kegg_lookup, NODE_PATHWAYS),
    _spec("go_annotations", "Gene Ontology terms of a protein with evidence codes and PMIDs, best documented first.",
          {"protein": _PROTEIN, "aspect": {"type": "string", "enum": list(_ASPECTS)}, "species": _SPECIES,
           "include_electronic": {"type": "boolean", "description": "also IEA annotations (default false)"}, "limit": _LIMIT},
          ["protein"], go_annotations, NODE_PATHWAYS),
    _spec("protein_domains", "Domains, families and sites of a protein from InterPro (Pfam, CDD, SMART …) with residue ranges.",
          {"protein": _PROTEIN, "species": _SPECIES, "all_signatures": {"type": "boolean", "description": "also every member-database "
                                                                        "signature"}}, ["protein"], protein_domains, NODE_PATHWAYS),
    _spec("opentargets_search", "Open Targets: the diseases associated with a gene plus its drugs, clinical candidates and "
          "tractability (gene), or the top targets of a disease (disease). Scores 0-1 by evidence type.",
          {"gene": {"type": "string"}, "disease": {"type": "string"}, "limit": _LIMIT}, [], opentargets_search, NODE_DRUGS),
    _spec("clinical_trials", "Search ClinicalTrials.gov by condition, intervention, words, status (RECRUITING, COMPLETED …) and phase "
          "(1-4), or read one trial by nct_id.",
          {"condition": {"type": "string"}, "intervention": {"type": "string"}, "query": {"type": "string"},
           "status": {"type": "array", "items": {"type": "string"}}, "phase": {"type": "integer"}, "nct_id": {"type": "string"},
           "limit": _LIMIT}, [], clinical_trials, NODE_DRUGS),
    _spec("drug_label", "FDA label of a drug from openFDA (indications, mechanism, warnings, interactions …) and its most reported "
          "adverse events.",
          {"drug": {"type": "string"}, "sections": {"type": "array", "items": {"type": "string", "enum": list(_LABEL_SECTIONS)}},
           "adverse_events": {"type": "boolean"}}, ["drug"], drug_label, NODE_DRUGS),
    _spec("bindingdb_ligands", "Measured small-molecule ligands of a protein from BindingDB at or below an affinity cutoff, strongest "
          "first: SMILES, Ki/Kd/IC50/EC50 in nM, PMID/DOI.",
          {"protein": _PROTEIN, "cutoff_nM": {"type": "number", "description": "default 100"},
           "type": {"type": "string", "enum": ["Ki", "Kd", "IC50", "EC50"]}, "species": _SPECIES, "limit": _LIMIT}, ["protein"],
          bindingdb_ligands, NODE_DRUGS),
    _spec("biogrid_interactions", "Curated interactions from BioGRID with the experiments and PMIDs behind them: partners of one gene, "
          "or interactions among several. Needs a (free) BioGRID key. add_to_graph=true records INTERACTS_WITH edges.",
          {"genes": {"type": "array", "items": {"type": "string"}}, "species": _SPECIES,
           "evidence": {"type": "string", "enum": ["physical", "genetic"]},
           "partners": {"type": "boolean", "description": "with several genes: also partners outside the list"},
           "limit": _LIMIT, "add_to_graph": {"type": "boolean"}}, ["genes"], biogrid_interactions, NODE_INTERACTIONS),
    _spec("omim_search", "Mendelian disorders and their genes from OMIM: search by words, or read one entry by MIM number. Needs an "
          "OMIM key.", {"query": {"type": "string"}, "limit": _LIMIT}, ["query"], omim_search, NODE_INTERACTIONS),
]
