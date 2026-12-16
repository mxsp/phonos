"""
Public database connectors for Phonos: RCSB PDB, AlphaFold DB, UniProt and PubChem
(NCBI Protein, NCBI Nucleotide and ChEMBL are in ``public_databases_more.py``).

One implementation serves the Databases view, the Pandora tools and job submission.
Every connector offers:

* ``search_page(query, limit, offset, filters)`` -> ``{"results": [...], "total": int}``.
  It raises :class:`DatabaseUnavailable` when the upstream service fails, so callers
  can tell "no hits" from "the service did not answer".
* ``search(query, limit)`` -> list (legacy: never raises, ``[]`` on failure).
* ``fetch_file(identifier, file_format)`` -> ``(bytes, filename)``.
* ``get_metadata(identifier)`` -> dict; raises ``LookupError`` for unknown entries.

:class:`PublicDatabaseManager` adds identifier validation, recognition of IDs that
belong to another database ("P69905 looks like a UniProt accession") and a short
in-memory cache, so paging and search-as-you-type do not hit the APIs again.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List, Optional, Tuple

import requests

from . import service_keys

logger = logging.getLogger(__name__)

USER_AGENT = "Phonos (Computational Biology Platform; +https://github.com/mxsp/phonos)"
TIMEOUT = 25
MAX_QUERY = 300
MAX_OFFSET = 500          # deepest result an upstream API is asked for
MAX_PAGE = 100

# ---------------------------------------------------------------------------
# identifiers
# ---------------------------------------------------------------------------
IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:\-]{0,63}$")
PDB_ID_RE = re.compile(r"^[0-9][A-Za-z0-9]{3}$")
UNIPROT_ACC_RE = re.compile(
    r"^(?:[OPQ][0-9][A-Z0-9]{3}[0-9]|[A-NR-Z][0-9](?:[A-Z][A-Z0-9]{2}[0-9]){1,2})(?:-\d{1,3})?$")
UNIPROT_NAME_RE = re.compile(r"^[A-Z0-9]{1,10}_[A-Z0-9]{1,5}$")
ALPHAFOLD_ID_RE = re.compile(r"^AF-([A-Z0-9]{6,10}(?:-\d{1,3})?)-F\d+(?:-model_v\d+)?$", re.IGNORECASE)
CID_RE = re.compile(r"^(?:CID[\s:_-]?)?(\d{1,10})$", re.IGNORECASE)
_ELEMENTS = set(
    "H He Li Be B C N O F Ne Na Mg Al Si P S Cl Ar K Ca Sc Ti V Cr Mn Fe Co Ni Cu Zn Ga Ge As Se Br Kr Rb Sr Y "
    "Zr Nb Mo Tc Ru Rh Pd Ag Cd In Sn Sb Te I Xe Cs Ba La Ce Pr Nd Pm Sm Eu Gd Tb Dy Ho Er Tm Yb Lu Hf Ta W Re "
    "Os Ir Pt Au Hg Tl Pb Bi Po At Rn Fr Ra Ac Th Pa U Np Pu Am Cm Bk Cf Es Fm Md No Lr".split())
_FORMULA_TOKEN = re.compile(r"([A-Z][a-z]?)(\d*)")

ORGANISMS = {"human": 9606, "mouse": 10090, "rat": 10116, "yeast": 559292, "ecoli": 83333,
             "e. coli": 83333, "zebrafish": 7955, "fly": 7227, "arabidopsis": 3702}


def _retry_pause(seconds: float) -> None:
    time.sleep(seconds)


def _limit_pause(seconds: float) -> None:
    from ..agent.concurrency import pause

    pause(seconds)


class DatabaseUnavailable(Exception):
    """The upstream service failed or timed out; the request may succeed later."""


def is_formula(text: str) -> bool:
    """True for a molecular formula such as C9H8O4 (real element symbols, at least one count)."""
    text = (text or "").strip()
    if not text or not text[0].isupper() or not any(ch.isdigit() for ch in text) or len(text) > 60:
        return False
    tokens = _FORMULA_TOKEN.findall(text)
    if "".join(symbol + count for symbol, count in tokens) != text or len(tokens) < 2:
        return False
    return all(symbol in _ELEMENTS for symbol, _ in tokens)


def alphafold_accession(identifier: str) -> str:
    """UniProt accession inside an AlphaFold id (AF-P69905-F1 → P69905); else the input, upper-cased."""
    text = (identifier or "").strip()
    match = ALPHAFOLD_ID_RE.match(text)
    return (match.group(1) if match else text).upper()


def detect_identifiers(query: str) -> List[Dict]:
    """Which databases the query looks like an identifier for (best guess first)."""
    text = (query or "").strip()
    upper = text.upper()
    out: List[Dict] = []
    formula = is_formula(text) and len(_FORMULA_TOKEN.findall(text)) >= 3  # C9H8O4, not an accession
    if formula:
        pass
    elif ALPHAFOLD_ID_RE.match(text):
        acc = alphafold_accession(text)
        out.append({"database": "alphafold", "id": upper, "kind": "AlphaFold model"})
        out.append({"database": "uniprot", "id": acc, "kind": "UniProt accession"})
    elif UNIPROT_ACC_RE.match(upper) and not PDB_ID_RE.match(text):
        out.append({"database": "uniprot", "id": upper, "kind": "UniProt accession"})
        out.append({"database": "alphafold", "id": upper, "kind": "AlphaFold model"})
    elif UNIPROT_NAME_RE.match(upper):
        out.append({"database": "uniprot", "id": upper, "kind": "UniProt entry name"})
        out.append({"database": "alphafold", "id": upper, "kind": "AlphaFold model"})
    if PDB_ID_RE.match(text) and any(ch.isalpha() for ch in text):
        out.append({"database": "pdb", "id": upper, "kind": "PDB ID"})
    if CID_RE.match(text):
        out.append({"database": "pubchem", "id": CID_RE.match(text).group(1), "kind": "PubChem CID"})
    elif formula or is_formula(text):
        out.append({"database": "pubchem", "id": text, "kind": "molecular formula"})
    if not out:
        from .public_databases_more import detect_more

        out = detect_more(text)
    for item in out:
        item["label"] = f"{item['kind']} {item['id']}"
    return out


def _clean(value, limit: int = 300) -> str:
    return " ".join(str(value or "").split())[:limit]


def _num(value):
    try:
        return float(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _first(items, default=None):
    return items[0] if isinstance(items, list) and items else default


def _date(value) -> Optional[str]:
    return str(value)[:10] if value else None


def _unique(values) -> List:
    seen, out = set(), []
    for value in values:
        if value and value not in seen:
            seen.add(value)
            out.append(value)
    return out


# ---------------------------------------------------------------------------
# small TTL cache (process-local)
# ---------------------------------------------------------------------------
class _TTLCache:
    def __init__(self, ttl_s: float, max_items: int):
        self.ttl_s = ttl_s
        self.max_items = max_items
        self._items: Dict[str, Tuple[float, object]] = {}
        self._lock = threading.Lock()

    def get(self, key: str):
        with self._lock:
            hit = self._items.get(key)
            if not hit:
                return None
            if time.monotonic() - hit[0] > self.ttl_s:
                self._items.pop(key, None)
                return None
            return hit[1]

    def put(self, key: str, value) -> None:
        with self._lock:
            if len(self._items) >= self.max_items:
                oldest = sorted(self._items.items(), key=lambda kv: kv[1][0])[: max(1, self.max_items // 4)]
                for old_key, _ in oldest:
                    self._items.pop(old_key, None)
            self._items[key] = (time.monotonic(), value)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()


# ============================================================================
# BASE CONNECTOR
# ============================================================================
class DatabaseConnector:
    """Base class for public database connectors."""

    id = ""
    default_format = ""
    formats: Tuple[str, ...] = ()

    def __init__(self, name: str, base_url: str):
        self.name = name
        self.base_url = base_url
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT})

    # -- search -----------------------------------------------------------
    def search_page(self, query: str, limit: int = 20, offset: int = 0, filters: Optional[dict] = None) -> Dict:
        raise NotImplementedError

    def search(self, query: str, limit: int = 20) -> List[Dict]:
        """Legacy search: a list of results, ``[]`` when anything goes wrong."""
        try:
            return self.search_page(query, limit=limit, offset=0)["results"]
        except Exception as exc:  # noqa: BLE001 - legacy callers expect a list
            logger.warning("%s search failed: %s", self.name, exc)
            return []

    def clean_filters(self, filters: Optional[dict]) -> dict:
        return {}

    # -- entries ----------------------------------------------------------
    def fetch_file(self, identifier: str, file_format: str = None) -> Tuple[bytes, str]:
        raise NotImplementedError

    def get_metadata(self, identifier: str) -> Dict:
        raise NotImplementedError

    # -- HTTP -------------------------------------------------------------
    def _request(self, method: str, url: str, *, ok_missing: bool = False, timeout: int = TIMEOUT,
                 max_retries: int = 2, **kwargs) -> Optional[requests.Response]:
        """HTTP with retries for timeouts and 5xx/429 only.

        Returns ``None`` for 404 (and 400/204 when ``ok_missing``) so callers can treat
        "not found" as an empty answer; raises :class:`DatabaseUnavailable` otherwise.
        """
        last: Exception | None = None
        # The API key of the service goes on the wire only; ``url`` stays clean for messages.
        wire, headers = service_keys.authorize(url, kwargs.pop("headers", None) or {})
        if headers:
            kwargs["headers"] = headers
        for attempt in range(max_retries + 1):
            try:
                service_keys.throttle(url, _limit_pause)
            except service_keys.RateLimited as exc:
                raise DatabaseUnavailable(str(exc)) from exc
            try:
                response = self.session.request(method, wire, timeout=timeout, **kwargs)
            except requests.exceptions.RequestException as exc:
                last = exc
            else:
                status = response.status_code
                if status == 404 or (ok_missing and status in (204, 400)):
                    return None
                if status < 400:
                    return response
                if status != 429 and status < 500:
                    raise DatabaseUnavailable(f"{self.name} rejected the request (HTTP {status}).")
                last = DatabaseUnavailable(f"{self.name} answered HTTP {status}.")
            if attempt < max_retries:
                _retry_pause(0.6 * (attempt + 1))
        if isinstance(last, DatabaseUnavailable):
            raise last
        raise DatabaseUnavailable(f"{self.name} did not answer ({type(last).__name__}). Try again in a moment.")

    def _safe_request(self, url: str, timeout: int = TIMEOUT, max_retries: int = 3) -> requests.Response:
        """Kept for older callers: GET that raises on any failure."""
        response = self._request("GET", url, timeout=timeout, max_retries=max_retries - 1)
        if response is None:
            raise LookupError(f"{self.name}: not found ({url})")
        return response


# ============================================================================
# PROTEIN DATA BANK (RCSB)
# ============================================================================
_PDB_SEARCH_FIELDS = """
    rcsb_id
    struct { title }
    struct_keywords { pdbx_keywords }
    exptl { method }
    rcsb_entry_info { resolution_combined deposited_atom_count polymer_entity_count molecular_weight }
    rcsb_accession_info { deposit_date initial_release_date }
    polymer_entities {
      rcsb_entity_source_organism { ncbi_scientific_name }
      rcsb_polymer_entity { pdbx_description }
      rcsb_polymer_entity_container_identifiers { uniprot_ids }
    }
    nonpolymer_entities { nonpolymer_comp { chem_comp { id name } } }
"""
_PDB_DETAIL_FIELDS = _PDB_SEARCH_FIELDS + """
    audit_author { name }
    rcsb_primary_citation { title journal_abbrev year pdbx_database_id_DOI pdbx_database_id_PubMed }
"""
_PDB_IGNORED_LIGANDS = {"HOH", "DOD", "SO4", "PO4", "GOL", "EDO", "CL", "NA", "K", "MG", "ZN", "CA", "ACT", "DMS"}


class PDBConnector(DatabaseConnector):
    """RCSB Protein Data Bank: full-text search, GraphQL metadata, coordinate files."""

    id = "pdb"
    default_format = "pdb"
    formats = ("pdb", "cif", "xml")

    def __init__(self):
        super().__init__("PDB", "https://data.rcsb.org")
        self.search_url = "https://search.rcsb.org/rcsbsearch/v2/query"
        self.graphql_url = "https://data.rcsb.org/graphql"
        self.files_url = "https://files.rcsb.org/download"

    def search_page(self, query, limit=20, offset=0, filters=None):
        text = query.strip()
        if PDB_ID_RE.match(text):
            pdb_id = text.upper()
            meta = self._entries([pdb_id], _PDB_SEARCH_FIELDS)
            if pdb_id in meta:
                return {"results": [self._row(pdb_id, meta[pdb_id])], "total": 1, "exact": True}
        payload = {
            "query": {"type": "terminal", "service": "full_text", "parameters": {"value": text}},
            "return_type": "entry",
            "request_options": {
                "paginate": {"start": int(offset), "rows": int(limit)},
                "results_content_type": ["experimental"],
                "sort": [{"sort_by": "score", "direction": "desc"}],
                "scoring_strategy": "combined",
            },
        }
        response = self._request("POST", self.search_url, json=payload, ok_missing=True)
        if response is None or response.status_code == 204:
            return {"results": [], "total": 0}
        data = response.json()
        ids = [r.get("identifier") for r in data.get("result_set") or [] if r.get("identifier")]
        meta = self._entries(ids, _PDB_SEARCH_FIELDS) if ids else {}
        return {"results": [self._row(pdb_id, meta.get(pdb_id, {})) for pdb_id in ids],
                "total": int(data.get("total_count") or len(ids))}

    def _entries(self, ids: List[str], fields: str) -> Dict[str, Dict]:
        query = "query($ids: [String!]!) { entries(entry_ids: $ids) { %s } }" % fields
        response = self._request("POST", self.graphql_url, json={"query": query, "variables": {"ids": ids}})
        data = response.json() if response is not None else {}
        if data.get("errors") and not data.get("data"):
            raise DatabaseUnavailable("PDB metadata query failed: " + _clean(data["errors"][0].get("message"), 200))
        return {e["rcsb_id"]: e for e in ((data.get("data") or {}).get("entries") or []) if e and e.get("rcsb_id")}

    @staticmethod
    def _summary(entry: Dict) -> Dict:
        info = entry.get("rcsb_entry_info") or {}
        polymers = entry.get("polymer_entities") or []
        organisms = _unique(o.get("ncbi_scientific_name") for p in polymers
                            for o in (p.get("rcsb_entity_source_organism") or []))
        molecules = _unique((p.get("rcsb_polymer_entity") or {}).get("pdbx_description") for p in polymers)
        uniprot = _unique(acc for p in polymers
                          for acc in ((p.get("rcsb_polymer_entity_container_identifiers") or {}).get("uniprot_ids") or []))
        ligands = _unique(((n.get("nonpolymer_comp") or {}).get("chem_comp") or {}).get("id")
                          for n in (entry.get("nonpolymer_entities") or []))
        accession = entry.get("rcsb_accession_info") or {}
        return {
            "title": (entry.get("struct") or {}).get("title"),
            "description": ", ".join(molecules[:4]) + (" …" if len(molecules) > 4 else ""),
            "organism": ", ".join(organisms[:3]) or None,
            "method": _first([e.get("method") for e in entry.get("exptl") or []]),
            "resolution": _num(_first(info.get("resolution_combined"))),
            "classification": (entry.get("struct_keywords") or {}).get("pdbx_keywords"),
            "molecular_weight_kda": _num(info.get("molecular_weight")),
            "atoms": info.get("deposited_atom_count"),
            "entities": info.get("polymer_entity_count"),
            "ligands": [lig for lig in ligands if lig not in _PDB_IGNORED_LIGANDS][:12],
            "uniprot_ids": uniprot[:12],
            "deposition_date": _date(accession.get("deposit_date")),
            "release_date": _date(accession.get("initial_release_date")),
        }

    def _row(self, pdb_id: str, entry: Dict) -> Dict:
        row = {"id": pdb_id, "database": "PDB", "url": f"https://www.rcsb.org/structure/{pdb_id}"}
        row.update(self._summary(entry or {}))  # every key present, None when unknown
        row["title"] = row.get("title") or pdb_id
        return row

    def get_metadata(self, pdb_id: str) -> Dict:
        pdb_id = pdb_id.strip().upper()
        entry = self._entries([pdb_id], _PDB_DETAIL_FIELDS).get(pdb_id)
        if not entry:
            raise LookupError(f"PDB entry {pdb_id} was not found.")
        meta = {"id": pdb_id, "url": f"https://www.rcsb.org/structure/{pdb_id}"}
        meta.update(self._summary(entry))
        authors = [a.get("name") for a in entry.get("audit_author") or [] if a.get("name")]
        meta["authors"] = ", ".join(authors[:8]) + (" et al." if len(authors) > 8 else "")
        citation = entry.get("rcsb_primary_citation") or {}
        if citation.get("title"):
            meta["citation"] = {
                "title": citation.get("title"), "journal": citation.get("journal_abbrev"),
                "year": citation.get("year"), "doi": citation.get("pdbx_database_id_DOI"),
                "pubmed": citation.get("pdbx_database_id_PubMed"),
            }
        return meta

    def fetch_file(self, pdb_id: str, file_format: str = "pdb") -> Tuple[bytes, str]:
        """Coordinates as PDB, mmCIF or PDBML. Large entries exist only as mmCIF: a PDB request falls back."""
        pdb_id = pdb_id.strip().upper()
        ext = {"pdb": "pdb", "cif": "cif", "mmcif": "cif", "xml": "xml"}.get((file_format or "pdb").lower(), "pdb")
        response = self._request("GET", f"{self.files_url}/{pdb_id}.{ext}")
        if response is None and ext == "pdb":
            ext = "cif"
            response = self._request("GET", f"{self.files_url}/{pdb_id}.cif")
        if response is None:
            raise LookupError(f"PDB entry {pdb_id} has no downloadable {ext.upper()} file.")
        return response.content, f"{pdb_id}.{ext}"


# ============================================================================
# UNIPROT
# ============================================================================
_UNIPROT_FIELDS = ("accession,id,protein_name,gene_names,organism_name,organism_id,length,mass,reviewed,"
                   "annotation_score")


def _protein_name(entry: Dict) -> Optional[str]:
    desc = entry.get("proteinDescription") or {}
    for key in ("recommendedName",):
        value = ((desc.get(key) or {}).get("fullName") or {}).get("value")
        if value:
            return value
    for item in desc.get("submissionNames") or desc.get("alternativeNames") or []:
        value = (item.get("fullName") or {}).get("value")
        if value:
            return value
    return None


def _gene_name(entry: Dict) -> Optional[str]:
    gene = _first(entry.get("genes") or [], {}) or {}
    return (gene.get("geneName") or {}).get("value") or _first([(o or {}).get("value") for o in gene.get("orderedLocusNames") or []])


class UniProtConnector(DatabaseConnector):
    """UniProtKB: protein sequences and annotation."""

    id = "uniprot"
    default_format = "fasta"
    formats = ("fasta", "txt", "xml", "json")

    def __init__(self):
        super().__init__("UniProt", "https://rest.uniprot.org")
        self.search_url = "https://rest.uniprot.org/uniprotkb/search"

    def clean_filters(self, filters):
        filters = filters or {}
        out = {}
        reviewed = filters.get("reviewed")
        if isinstance(reviewed, str):
            reviewed = reviewed.strip().lower() in ("1", "true", "yes", "on")
        if reviewed:
            out["reviewed"] = True
        organism = str(filters.get("organism") or "").strip().lower()
        if organism:
            taxon = ORGANISMS.get(organism) or (int(organism) if organism.isdigit() else None)
            if taxon:
                out["organism"] = int(taxon)
        return out

    @staticmethod
    def build_query(query: str, filters: Optional[dict] = None) -> str:
        text = query.strip()
        upper = text.upper()
        if UNIPROT_ACC_RE.match(upper) and not PDB_ID_RE.match(text):
            text = f"accession:{upper}"
        elif UNIPROT_NAME_RE.match(upper):
            text = f"id:{upper}"
        parts = [f"({text})"]
        if (filters or {}).get("reviewed"):
            parts.append("(reviewed:true)")
        if (filters or {}).get("organism"):
            parts.append(f"(organism_id:{int(filters['organism'])})")
        return " AND ".join(parts)

    @staticmethod
    def _row(entry: Dict) -> Dict:
        accession = entry.get("primaryAccession") or ""
        organism = (entry.get("organism") or {})
        name = _protein_name(entry) or accession
        reviewed = "reviewed" in str(entry.get("entryType") or "").lower() and "unreviewed" not in str(
            entry.get("entryType") or "").lower()
        return {
            "id": accession,
            "entry_name": entry.get("uniProtkbId"),
            "title": name,
            "description": f"{name} · {organism.get('scientificName')}" if organism.get("scientificName") else name,
            "organism": organism.get("scientificName"),
            "taxon_id": organism.get("taxonId"),
            "gene": _gene_name(entry),
            "sequence_length": (entry.get("sequence") or {}).get("length"),
            "mass": (entry.get("sequence") or {}).get("molWeight"),
            "reviewed": reviewed,
            "annotation_score": entry.get("annotationScore"),
            "database": "UniProt",
            "url": f"https://www.uniprot.org/uniprotkb/{accession}/entry",
        }

    def search_page(self, query, limit=20, offset=0, filters=None):
        size = min(int(offset) + int(limit), MAX_OFFSET)
        if size <= offset:
            return {"results": [], "total": 0}
        params = {"query": self.build_query(query, filters), "format": "json", "size": size,
                  "fields": _UNIPROT_FIELDS}
        response = self._request("GET", self.search_url, params=params, ok_missing=True)
        if response is None:
            return {"results": [], "total": 0}
        rows = [self._row(e) for e in (response.json().get("results") or [])]
        try:
            total = int(response.headers.get("x-total-results") or len(rows))
        except ValueError:
            total = len(rows)
        return {"results": rows[offset:offset + limit], "total": total}

    def fetch_entry(self, uniprot_id: str, format: str = "json"):  # noqa: A002 - kept for older callers
        """The raw entry: parsed JSON for ``json``, text for the other formats."""
        content, _ = self.fetch_file(uniprot_id, format)
        if format == "json":
            return json.loads(content.decode("utf-8"))
        return content.decode("utf-8", errors="replace")

    def get_metadata(self, uniprot_id: str) -> Dict:
        accession = uniprot_id.strip().upper()
        response = self._request("GET", f"https://rest.uniprot.org/uniprotkb/{urllib.parse.quote(accession)}.json",
                                 ok_missing=True)
        if response is None:
            raise LookupError(f"UniProt entry {accession} was not found.")
        entry = response.json()
        row = self._row(entry)
        sequence = entry.get("sequence") or {}
        comments = entry.get("comments") or []

        def comment_text(kind: str) -> Optional[str]:
            for item in comments:
                if item.get("commentType") == kind:
                    texts = [t.get("value") for t in item.get("texts") or [] if t.get("value")]
                    if texts:
                        return " ".join(texts)
            return None

        locations = _unique(
            ((loc.get("location") or {}).get("value"))
            for item in comments if item.get("commentType") == "SUBCELLULAR LOCATION"
            for loc in item.get("subcellularLocations") or [])
        xrefs = entry.get("uniProtKBCrossReferences") or []
        pdb_ids = _unique(x.get("id") for x in xrefs if x.get("database") == "PDB")
        has_alphafold = any(x.get("database") == "AlphaFoldDB" for x in xrefs)
        keywords = _unique(k.get("name") for k in entry.get("keywords") or [])
        row.update({
            "id": entry.get("primaryAccession") or accession,
            "gene_name": row.get("gene"),
            "function": comment_text("FUNCTION"),
            "subcellular_location": ", ".join(locations[:6]) or None,
            "keywords": ", ".join(keywords[:12]) or None,
            "status": entry.get("entryType"),
            "sequence": sequence.get("value") or "",
            "pdb_ids": pdb_ids[:30],
            "pdb_count": len(pdb_ids),
            "alphafold": has_alphafold,
            "last_updated": (entry.get("entryAudit") or {}).get("lastAnnotationUpdateDate"),
        })
        return row

    def fetch_file(self, uniprot_id: str, file_format: str = "fasta") -> Tuple[bytes, str]:
        accession = uniprot_id.strip().upper()
        ext = {"fasta": "fasta", "txt": "txt", "xml": "xml", "json": "json"}.get((file_format or "fasta").lower(),
                                                                                  "fasta")
        response = self._request("GET", f"https://rest.uniprot.org/uniprotkb/{urllib.parse.quote(accession)}.{ext}",
                                 ok_missing=True)
        if response is None:
            raise LookupError(f"UniProt entry {accession} was not found.")
        return response.content, f"{accession}.{ext}"


# ============================================================================
# ALPHAFOLD PROTEIN STRUCTURE DATABASE
# ============================================================================
class AlphaFoldConnector(DatabaseConnector):
    """AlphaFold DB predictions, found by UniProt accession, AlphaFold id, gene or protein name."""

    id = "alphafold"
    default_format = "pdb"
    formats = ("pdb", "cif")

    def __init__(self, uniprot: Optional[UniProtConnector] = None):
        super().__init__("AlphaFold DB", "https://alphafold.ebi.ac.uk")
        self.api_url = "https://alphafold.ebi.ac.uk/api"
        self.files_url = "https://alphafold.ebi.ac.uk/files"
        self.uniprot = uniprot or UniProtConnector()

    def clean_filters(self, filters):
        return self.uniprot.clean_filters(filters)

    def _prediction(self, accession: str) -> Optional[Dict]:
        """The prediction record for an accession, or None when AlphaFold DB has none."""
        response = self._request("GET", f"{self.api_url}/prediction/{urllib.parse.quote(accession)}", ok_missing=True)
        if response is None:
            return None
        data = response.json()
        records = data if isinstance(data, list) else [data]
        records = [r for r in records if isinstance(r, dict)]
        if not records:
            return None
        return next((r for r in records if str(r.get("entryId", "")).endswith("-F1")), records[0])

    @staticmethod
    def _length(entry: Dict):
        start, end = entry.get("uniprotStart"), entry.get("uniprotEnd")
        if isinstance(start, int) and isinstance(end, int):
            return end - start + 1
        return len(entry.get("uniprotSequence") or "") or None

    def _row(self, entry: Dict) -> Dict:
        accession = entry.get("uniprotAccession") or ""
        entry_id = entry.get("entryId") or f"AF-{accession}-F1"
        description = entry.get("uniprotDescription") or accession
        return {
            "id": entry_id,
            "uniprot_id": accession,
            "title": description,
            "description": f"Predicted structure of {description}",
            "organism": entry.get("organismScientificName"),
            "gene": entry.get("gene"),
            "plddt": _num(entry.get("globalMetricValue")),
            "model_version": entry.get("latestVersion"),
            "sequence_length": self._length(entry),
            "reviewed": entry.get("isReviewed"),
            "database": "AlphaFold",
            "url": f"https://alphafold.ebi.ac.uk/entry/{accession}",
        }

    def search_page(self, query, limit=20, offset=0, filters=None):
        text = query.strip()
        upper = text.upper()
        accession = None
        if ALPHAFOLD_ID_RE.match(text):
            accession = alphafold_accession(text)
        elif UNIPROT_ACC_RE.match(upper) and not PDB_ID_RE.match(text):
            accession = upper
        if accession:
            entry = self._prediction(accession)
            return {"results": [self._row(entry)] if entry else [], "total": 1 if entry else 0, "exact": True}
        # A gene, protein or entry name: find the proteins in UniProt (reviewed first unless the
        # user turned the filter off), then keep the accessions that have a model.
        up_filters = dict(filters or {})
        page = self.uniprot.search_page(text, limit=limit, offset=offset, filters=up_filters)
        accessions = [row["id"] for row in page["results"] if row.get("id")]
        if not accessions:
            return {"results": [], "total": page["total"], "via": "uniprot"}
        with ThreadPoolExecutor(max_workers=min(8, len(accessions))) as pool:
            entries = list(pool.map(self._safe_prediction, accessions))
        results = [self._row(entry) for entry in entries if entry]
        return {"results": results, "total": page["total"], "via": "uniprot"}

    def _safe_prediction(self, accession: str) -> Optional[Dict]:
        try:
            return self._prediction(accession)
        except DatabaseUnavailable:
            return None

    def get_metadata(self, identifier: str) -> Dict:
        accession = alphafold_accession(identifier)
        if UNIPROT_NAME_RE.match(accession):
            hit = _first(self.uniprot.search_page(accession, limit=1)["results"])
            accession = hit["id"] if hit else accession
        entry = self._prediction(accession)
        if not entry:
            raise LookupError(f"AlphaFold DB has no prediction for {accession}.")
        row = self._row(entry)
        bands = {key: _num(entry.get(field)) for key, field in (
            ("very_high", "fractionPlddtVeryHigh"), ("confident", "fractionPlddtConfident"),
            ("low", "fractionPlddtLow"), ("very_low", "fractionPlddtVeryLow"))}
        row.update({
            "title": f"AlphaFold model of {row['title']}",
            "confidence": row["plddt"],
            "plddt_bands": {k: v for k, v in bands.items() if v is not None},
            "model_date": _date(entry.get("modelCreatedDate")),
            "pae_image": entry.get("paeImageUrl"),
            "pdb_url": entry.get("pdbUrl"),
            "cif_url": entry.get("cifUrl"),
            "sequence": entry.get("uniprotSequence") or entry.get("sequence") or "",
            "tool": entry.get("toolUsed"),
        })
        return row

    def fetch_file(self, identifier: str, file_format: str = "pdb") -> Tuple[bytes, str]:
        accession = alphafold_accession(identifier)
        ext = {"pdb": "pdb", "cif": "cif", "mmcif": "cif"}.get((file_format or "pdb").lower(), "pdb")
        entry = self._prediction(accession)
        if not entry:
            raise LookupError(f"No AlphaFold prediction exists for '{accession}'. Check the UniProt accession at "
                              f"https://www.uniprot.org/uniprotkb/{accession}")
        version = entry.get("latestVersion") or 4
        entry_id = entry.get("entryId") or f"AF-{accession}-F1"
        url = entry.get("pdbUrl" if ext == "pdb" else "cifUrl") or f"{self.files_url}/{entry_id}-model_v{version}.{ext}"
        response = self._request("GET", url)
        if response is None:
            raise LookupError(f"The AlphaFold {ext.upper()} file for {accession} (v{version}) is not available.")
        return response.content, f"{entry_id}-model_v{version}.{ext}"


# ============================================================================
# PUBCHEM
# ============================================================================
_PUBCHEM_PROPS = ("MolecularFormula,MolecularWeight,IUPACName,Title,SMILES,ConnectivitySMILES,IsomericSMILES,"
                  "CanonicalSMILES,XLogP,TPSA,HBondDonorCount,HBondAcceptorCount,InChIKey,Charge")
MAX_CIDS = 200


def _smiles(props: Dict) -> Optional[str]:
    return (props.get("SMILES") or props.get("IsomericSMILES") or props.get("CanonicalSMILES")
            or props.get("ConnectivitySMILES"))


class PubChemConnector(DatabaseConnector):
    """PubChem compounds: search by name (with spelling suggestions), CID or molecular formula."""

    id = "pubchem"
    default_format = "sdf"
    formats = ("sdf", "sdf3d", "mol", "smiles", "json")

    def __init__(self):
        super().__init__("PubChem", "https://pubchem.ncbi.nlm.nih.gov")
        self.api_url = "https://pubchem.ncbi.nlm.nih.gov/rest/pug"
        self.autocomplete_url = "https://pubchem.ncbi.nlm.nih.gov/rest/autocomplete/compound"

    def _cids_for_name(self, name: str) -> List[int]:
        response = self._request("GET", f"{self.api_url}/compound/name/{urllib.parse.quote(name, safe='')}/cids/JSON",
                                 ok_missing=True)
        if response is None:
            return []
        return [int(c) for c in (response.json().get("IdentifierList") or {}).get("CID") or [] if c]

    def _cids(self, query: str) -> Tuple[List[int], Optional[str]]:
        text = query.strip()
        match = CID_RE.match(text)
        if match:
            return [int(match.group(1))], None
        if is_formula(text):
            response = self._request("GET", f"{self.api_url}/compound/fastformula/{text}/cids/JSON",
                                     params={"MaxRecords": MAX_CIDS}, ok_missing=True)
            cids = [int(c) for c in ((response.json().get("IdentifierList") or {}).get("CID") or [])] if response else []
            return cids[:MAX_CIDS], None
        cids = self._cids_for_name(text)
        if cids:
            return cids[:MAX_CIDS], None
        # Not an exact name: use PubChem's autocomplete to find names that start like the query.
        response = self._request("GET", f"{self.autocomplete_url}/{urllib.parse.quote(text, safe='')}/json",
                                 params={"limit": 8}, ok_missing=True)
        terms = ((response.json().get("dictionary_terms") or {}).get("compound") or []) if response else []
        if not terms:
            return [], None
        with ThreadPoolExecutor(max_workers=min(6, len(terms))) as pool:
            found = list(pool.map(self._safe_cids_for_name, terms[:8]))
        cids = _unique(cid for group in found for cid in group[:3])
        return cids[:MAX_CIDS], "similar names"

    def _safe_cids_for_name(self, name: str) -> List[int]:
        try:
            return self._cids_for_name(name)
        except DatabaseUnavailable:
            return []

    def _properties(self, cids: List[int]) -> List[Dict]:
        if not cids:
            return []
        joined = ",".join(str(c) for c in cids)
        response = self._request("GET", f"{self.api_url}/compound/cid/{joined}/property/{_PUBCHEM_PROPS}/JSON",
                                 ok_missing=True)
        if response is None:
            return []
        return (response.json().get("PropertyTable") or {}).get("Properties") or []

    @staticmethod
    def _row(props: Dict) -> Dict:
        cid = props.get("CID")
        return {
            "id": str(cid),
            "title": props.get("Title") or f"CID {cid}",
            "description": props.get("IUPACName"),
            "formula": props.get("MolecularFormula"),
            "molecular_weight": _num(props.get("MolecularWeight")),
            "smiles": _smiles(props),
            "xlogp": props.get("XLogP"),
            "tpsa": props.get("TPSA"),
            "inchikey": props.get("InChIKey"),
            "database": "PubChem",
            "url": f"https://pubchem.ncbi.nlm.nih.gov/compound/{cid}",
        }

    def search_page(self, query, limit=20, offset=0, filters=None):
        cids, matched = self._cids(query)
        page = cids[offset:offset + limit]
        props = {int(p.get("CID")): p for p in self._properties(page) if p.get("CID")}
        results = [self._row(props[cid]) for cid in page if cid in props]
        out = {"results": results, "total": len(cids)}
        if matched:
            out["matched"] = matched
        return out

    def get_metadata(self, cid: str) -> Dict:
        match = CID_RE.match(str(cid).strip())
        if not match:
            raise LookupError(f"'{cid}' is not a PubChem CID.")
        cid_num = int(match.group(1))
        props = _first(self._properties([cid_num]))
        if not props:
            raise LookupError(f"PubChem compound {cid_num} was not found.")
        description = None
        try:
            response = self._request("GET", f"{self.api_url}/compound/cid/{cid_num}/description/JSON",
                                     ok_missing=True, max_retries=0, timeout=10)
            if response is not None:
                infos = (response.json().get("InformationList") or {}).get("Information") or []
                description = next((i.get("Description") for i in infos if i.get("Description")), None)
        except DatabaseUnavailable:
            pass
        row = self._row(props)
        row.update({
            "description": description or props.get("IUPACName"),
            "iupac_name": props.get("IUPACName"),
            "molecular_formula": props.get("MolecularFormula"),
            "isomeric_smiles": _smiles(props),
            "h_bond_donor_count": props.get("HBondDonorCount"),
            "h_bond_acceptor_count": props.get("HBondAcceptorCount"),
            "charge": props.get("Charge"),
        })
        return row

    def fetch_file(self, cid: str, file_format: str = "sdf") -> Tuple[bytes, str]:
        """SDF (2D record), SDF 3D conformer, MOL, SMILES or JSON for a CID."""
        match = CID_RE.match(str(cid).strip())
        if not match:
            raise ValueError(f"'{cid}' is not a PubChem CID.")
        cid_num = int(match.group(1))
        fmt = (file_format or "sdf").lower()
        if fmt in ("smiles", "smi"):
            props = _first(self._properties([cid_num]))
            if not props or not _smiles(props):
                raise LookupError(f"PubChem compound {cid_num} has no SMILES.")
            return (_smiles(props) + f"\tCID_{cid_num}\n").encode(), f"CID_{cid_num}.smi"
        if fmt == "json":
            response = self._request("GET", f"{self.api_url}/compound/cid/{cid_num}/JSON", ok_missing=True)
            if response is None:
                raise LookupError(f"PubChem compound {cid_num} was not found.")
            return response.content, f"CID_{cid_num}.json"
        if fmt in ("sdf3d", "3d", "pdb"):
            # PubChem serves no PDB format; the 3D conformer as SDF is the structural equivalent.
            response = self._request("GET", f"{self.api_url}/compound/cid/{cid_num}/record/SDF",
                                     params={"record_type": "3d"}, ok_missing=True)
            if response is not None:
                return response.content, f"CID_{cid_num}_3d.sdf"
            fmt = "sdf"  # no 3D conformer (salts, large molecules): the 2D record
        response = self._request("GET", f"{self.api_url}/compound/cid/{cid_num}/record/SDF", ok_missing=True)
        if response is None:
            raise LookupError(f"PubChem compound {cid_num} was not found.")
        ext = "mol" if fmt == "mol" else "sdf"
        content = response.content
        if ext == "mol":
            content = content.split(b"$$$$")[0].rstrip() + b"\n"
        return content, f"CID_{cid_num}.{ext}"


# ============================================================================
# MANAGER
# ============================================================================
DATABASES_INFO = [
    {
        "id": "pdb", "name": "Protein Data Bank", "shortName": "PDB", "color": "#10b981",
        "description": "Experimentally determined structures of proteins, nucleic acids and complexes (RCSB).",
        "searchPlaceholder": "Protein name, keyword or PDB ID (4HHB)…",
        "exampleQueries": ["hemoglobin", "4HHB", "SARS-CoV-2 spike", "kinase inhibitor"],
        "idFormat": "4 characters starting with a digit, e.g. 4HHB",
        "formats": [{"id": "pdb", "label": "PDB"}, {"id": "cif", "label": "mmCIF"}, {"id": "xml", "label": "PDBML"}],
        "defaultFormat": "pdb", "filters": [],
    },
    {
        "id": "uniprot", "name": "UniProt", "shortName": "UniProt", "color": "#6366f1",
        "description": "Protein sequences with function, location and cross-references (UniProtKB).",
        "searchPlaceholder": "Protein, gene, accession (P69905) or entry name (HBA_HUMAN)…",
        "exampleQueries": ["insulin", "BRCA1", "P69905", "HBA_HUMAN"],
        "idFormat": "accession such as P69905 or entry name such as HBA_HUMAN",
        "formats": [{"id": "fasta", "label": "FASTA"}, {"id": "txt", "label": "UniProt text"},
                    {"id": "xml", "label": "XML"}, {"id": "json", "label": "JSON"}],
        "defaultFormat": "fasta",
        "filters": [
            {"key": "reviewed", "type": "toggle", "label": "Reviewed (Swiss-Prot)"},
            {"key": "organism", "type": "select", "label": "Organism",
             "options": [{"value": "", "label": "Any organism"}, {"value": "9606", "label": "Human"},
                         {"value": "10090", "label": "Mouse"}, {"value": "10116", "label": "Rat"},
                         {"value": "559292", "label": "Yeast"}, {"value": "83333", "label": "E. coli"}]},
        ],
    },
    {
        "id": "alphafold", "name": "AlphaFold Database", "shortName": "AlphaFold", "color": "#8b5cf6",
        "description": "Predicted protein structures with per-residue confidence (pLDDT), by EMBL-EBI and DeepMind.",
        "searchPlaceholder": "Gene or protein name, UniProt accession or AF-…-F1 id…",
        "exampleQueries": ["P69905", "BRCA1", "insulin receptor", "AF-Q9Y6K9-F1"],
        "idFormat": "UniProt accession (P69905) or AlphaFold id (AF-P69905-F1)",
        "formats": [{"id": "pdb", "label": "PDB"}, {"id": "cif", "label": "mmCIF"}],
        "defaultFormat": "pdb",
        "filters": [
            {"key": "reviewed", "type": "toggle", "label": "Reviewed proteins only"},
            {"key": "organism", "type": "select", "label": "Organism",
             "options": [{"value": "", "label": "Any organism"}, {"value": "9606", "label": "Human"},
                         {"value": "10090", "label": "Mouse"}, {"value": "559292", "label": "Yeast"}]},
        ],
    },
    {
        "id": "pubchem", "name": "PubChem", "shortName": "PubChem", "color": "#f59e0b",
        "description": "Small molecules with properties, identifiers and 2D/3D structures (NCBI).",
        "searchPlaceholder": "Compound name, CID (2244) or formula (C9H8O4)…",
        "exampleQueries": ["aspirin", "caffeine", "2244", "C9H8O4"],
        "idFormat": "numeric CID such as 2244",
        "formats": [{"id": "sdf", "label": "SDF (2D)"}, {"id": "sdf3d", "label": "SDF (3D conformer)"},
                    {"id": "mol", "label": "MOL"}, {"id": "smiles", "label": "SMILES"}, {"id": "json", "label": "JSON"}],
        "defaultFormat": "sdf", "filters": [],
    },
]


class PublicDatabaseManager:
    """All connectors behind one interface, with validation and caching."""

    SEARCH_TTL_S = 600
    META_TTL_S = 1800
    BROWSE = False            # an empty query lists entries (only the local copies can do that)
    MAX_OFFSET = MAX_OFFSET

    def __init__(self):
        uniprot = UniProtConnector()
        self.databases = {
            "pdb": PDBConnector(),
            "alphafold": AlphaFoldConnector(uniprot),
            "uniprot": uniprot,
            "pubchem": PubChemConnector(),
        }
        from .public_databases_more import CONNECTORS

        self.databases.update({cls.id: cls() for cls in CONNECTORS})
        self._search_cache = _TTLCache(self.SEARCH_TTL_S, 256)
        self._meta_cache = _TTLCache(self.META_TTL_S, 256)

    # -- lookup -----------------------------------------------------------
    def get_connector(self, database: str) -> Optional[DatabaseConnector]:
        return self.databases.get(str(database or "").strip().lower())

    def _require(self, database: str) -> DatabaseConnector:
        connector = self.get_connector(database)
        if not connector:
            raise ValueError(f"Unknown database '{database}'. Use one of: {', '.join(self.databases)}.")
        return connector

    @staticmethod
    def check_identifier(identifier: str) -> str:
        text = str(identifier or "").strip()
        if not IDENTIFIER_RE.match(text):
            raise ValueError(f"'{_clean(identifier, 80)}' is not a valid database identifier.")
        return text

    # -- search -----------------------------------------------------------
    def search_page(self, database: str, query: str, limit: int = 20, offset: int = 0,
                    filters: Optional[dict] = None) -> Dict:
        """One page of results with the total; raises ValueError or DatabaseUnavailable."""
        connector = self._require(database)
        text = _clean(query, MAX_QUERY)
        if len(text) < 2 and not (self.BROWSE and not text):
            raise ValueError("Enter at least 2 characters.")
        limit = max(1, min(int(limit or 20), MAX_PAGE))
        offset = max(0, min(int(offset or 0), self.MAX_OFFSET))
        clean = connector.clean_filters(filters)
        key = json.dumps([connector.id, text.lower(), limit, offset, clean], sort_keys=True)
        cached = self._search_cache.get(key)
        if cached is not None:
            return {**cached, "results": [dict(r) for r in cached["results"]], "cached": True}
        page = connector.search_page(text, limit=limit, offset=offset, filters=clean)
        results = list(page.get("results") or [])
        total = max(int(page.get("total") or 0), offset + len(results))
        out = {
            **page,
            "database": connector.id,
            "query": text,
            "filters": clean,
            "results": results,
            "total": total,
            "offset": offset,
            "limit": limit,
            "has_more": offset + len(results) < min(total, self.MAX_OFFSET) and len(results) > 0,
            "suggestions": [s for s in detect_identifiers(text) if s["database"] != connector.id],
        }
        self._search_cache.put(key, out)
        return out

    def search(self, database: str, query: str, limit: int = 20) -> List[Dict]:
        """Legacy list search (raises only for an unknown database)."""
        self._require(database)
        try:
            return self.search_page(database, query, limit=limit)["results"]
        except (DatabaseUnavailable, LookupError, ValueError) as exc:
            logger.warning("Search in %s failed: %s", database, exc)
            return []

    # -- entries ----------------------------------------------------------
    def get_metadata(self, database: str, identifier: str) -> Dict:
        connector = self._require(database)
        ident = self.check_identifier(identifier)
        key = f"{connector.id}:{ident.upper()}"
        cached = self._meta_cache.get(key)
        if cached is not None:
            return dict(cached)
        meta = connector.get_metadata(ident)
        self._meta_cache.put(key, meta)
        return dict(meta)

    def fetch_file(self, database: str, identifier: str, file_format: str = None) -> Tuple[bytes, str]:
        connector = self._require(database)
        ident = self.check_identifier(identifier)
        return connector.fetch_file(ident, (file_format or connector.default_format))

    def default_format(self, database: str) -> str:
        return self._require(database).default_format

    def get_available_databases(self) -> List[Dict]:
        from .public_databases_more import DATABASES_INFO_MORE

        return [dict(item) for item in (*DATABASES_INFO, *DATABASES_INFO_MORE) if item["id"] in self.databases]


_shared_manager: Optional[PublicDatabaseManager] = None
_shared_lock = threading.Lock()


def get_manager() -> PublicDatabaseManager:
    """The process-wide manager (connectors keep HTTP sessions and caches)."""
    global _shared_manager
    with _shared_lock:
        if _shared_manager is None:
            _shared_manager = PublicDatabaseManager()
        return _shared_manager


class _LazyManager:
    """``db_manager`` for older imports; resolves to :func:`get_manager` on first use."""

    def __getattr__(self, name):
        return getattr(get_manager(), name)


db_manager = _LazyManager()
