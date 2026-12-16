"""Databases view, Offline: the same interface as ``public_databases``, answered by the local container.

:func:`manager_for` picks the manager for a request. The offline manager has connectors for installed
databases only, and those connectors can do nothing but call the local container, so an offline search
cannot reach an outside service, not even as a fallback.
"""
from __future__ import annotations

import threading
from typing import Any, Dict, List, Optional, Tuple

from . import local_databases as local
from .public_databases import (
    ALPHAFOLD_ID_RE,
    DatabaseConnector,
    DatabaseUnavailable,
    PublicDatabaseManager,
    _TTLCache,
    get_manager,
)

SOURCES = ("online", "offline")

_ORGANISM = {"key": "organism", "type": "select", "label": "Organism",
             "options": [{"value": "", "label": "Any organism"}, {"value": "9606", "label": "Human"}, {"value": "10090", "label": "Mouse"},
                         {"value": "10116", "label": "Rat"}, {"value": "559292", "label": "Yeast"}, {"value": "83333", "label": "E. coli"}]}

# What is different offline. The rest (name, colour, examples) comes from the online entry when there is one.
_INFO: Dict[str, Dict[str, Any]] = {
    "uniprot": {
        "description": "Reviewed protein entries (Swiss-Prot) stored on this server.",
        "formats": [{"id": "fasta", "label": "FASTA"}, {"id": "txt", "label": "UniProt text"}], "defaultFormat": "fasta",
        "filters": [_ORGANISM]},
    "pdb": {
        "description": "Catalogue and sequences of all PDB entries stored on this server. Structure files only for entries kept offline.",
        "formats": [{"id": "fasta", "label": "FASTA (sequences)"}, {"id": "pdb", "label": "PDB (kept entries)"},
                    {"id": "cif", "label": "mmCIF (kept entries)"}], "defaultFormat": "fasta", "filters": []},
    "alphafold": {
        "description": "Predicted structures stored on this server.",
        "formats": [{"id": "pdb", "label": "PDB"}, {"id": "cif", "label": "mmCIF"}], "defaultFormat": "pdb", "filters": [_ORGANISM]},
    "chembl": {
        "description": "Structures of bioactive molecules stored on this server. Search by ChEMBL ID, InChIKey or exact SMILES.",
        "searchPlaceholder": "ChEMBL ID (CHEMBL25), InChIKey or exact SMILES…",
        "exampleQueries": ["CHEMBL25", "BSYNRYMUTXBXSQ-UHFFFAOYSA-N"],
        "formats": [{"id": "smiles", "label": "SMILES"}, {"id": "sdf", "label": "SDF (generated)"}], "defaultFormat": "smiles", "filters": []},
    "chebi": {
        "name": "ChEBI", "shortName": "ChEBI", "color": "#14b8a6", "localOnly": True,
        "description": "Checked small molecules of biological interest, stored on this server.",
        "searchPlaceholder": "Name, synonym, formula, CAS number or CHEBI:15377…",
        "exampleQueries": ["caffeine", "CHEBI:15377", "C8H10N4O2"], "idFormat": "CHEBI: and a number, e.g. CHEBI:15377",
        "formats": [{"id": "sdf", "label": "SDF"}, {"id": "mol", "label": "MOL"}, {"id": "smiles", "label": "SMILES"}],
        "defaultFormat": "sdf", "filters": []},
    "go": {
        "name": "Gene Ontology", "shortName": "GO", "color": "#0ea5e9", "localOnly": True,
        "description": "Terms for function, process and cellular location, stored on this server.",
        "searchPlaceholder": "Term, synonym or GO:0006915…", "exampleQueries": ["apoptotic process", "kinase activity", "GO:0006915"],
        "idFormat": "GO: and seven digits, e.g. GO:0006915",
        "formats": [{"id": "txt", "label": "OBO text"}, {"id": "json", "label": "JSON"}], "defaultFormat": "txt", "filters": []},
    "clinvar": {
        "name": "ClinVar", "shortName": "ClinVar", "color": "#e11d48", "localOnly": True,
        "description": "Human variants and their reported significance, stored on this server. For research, not for medical decisions.",
        "searchPlaceholder": "Gene, variant, condition, ClinVar ID or rs number…",
        "exampleQueries": ["BRCA1 pathogenic", "rs334", "cystic fibrosis"], "idFormat": "ClinVar variation ID or rs number",
        "formats": [{"id": "json", "label": "JSON"}], "defaultFormat": "json", "filters": []},
}

_SOURCE_URL = {
    "chebi": "https://www.ebi.ac.uk/chebi/searchId.do?chebiId={}",
    "go": "https://amigo.geneontology.org/amigo/term/{}",
    "clinvar": "https://www.ncbi.nlm.nih.gov/clinvar/variation/{}/",
}


def _guard(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except local.LocalUnavailable as exc:
        raise DatabaseUnavailable(str(exc)) from exc


class LocalConnector(DatabaseConnector):
    """One installed database."""

    def __init__(self, database: str):  # no HTTP session: nothing here may talk to the internet
        info = _INFO[database]
        self.id = database
        self.name = f"{info.get('name') or database} (local)"
        self.base_url = ""
        self.formats = tuple(f["id"] for f in info["formats"])
        self.default_format = info["defaultFormat"]

    def _request(self, *args, **kwargs):
        raise DatabaseUnavailable("Offline databases do not use the internet.")

    _safe_request = _request

    def clean_filters(self, filters: Optional[dict]) -> dict:
        value = str((filters or {}).get("organism") or "").strip()
        wanted = any(f["key"] == "organism" for f in _INFO[self.id]["filters"])
        return {"organism": value} if wanted and value.isdigit() and len(value) < 10 else {}

    def search_page(self, query: str, limit: int = 20, offset: int = 0, filters: Optional[dict] = None) -> Dict:
        page = _guard(local.search, self.id, query, limit, offset, (filters or {}).get("organism", ""))
        page["matched"] = "more than 10,000 matches, refine the search" if page.pop("capped", False) else None
        return page

    def get_metadata(self, identifier: str) -> Dict:
        meta = _guard(local.entry, self.id, self._identifier(identifier))
        if self.id == "uniprot":
            meta.update(gene_name=meta.get("gene"), status="Reviewed (Swiss-Prot)", function=meta.get("description"), alphafold=None)
        if self.id in _SOURCE_URL:
            meta["url"] = _SOURCE_URL[self.id].format(meta["id"])
        meta["local"] = True
        return meta

    def fetch_file(self, identifier: str, file_format: str = None) -> Tuple[bytes, str]:
        kind = str(file_format or self.default_format).lower()
        if kind not in self.formats:
            raise ValueError(f"Offline, {self.id} files are available as {', '.join(self.formats)}.")
        if self.id == "chembl" and kind == "sdf":
            return self._sdf(identifier)
        return _guard(local.file, self.id, self._identifier(identifier), kind)

    def _identifier(self, identifier: str) -> str:
        if self.id == "alphafold":
            m = ALPHAFOLD_ID_RE.match(identifier)
            if m and "-F1" in identifier.upper():
                return m.group(1).upper()
        return identifier

    def _sdf(self, identifier: str) -> Tuple[bytes, str]:
        """ChEMBL's local copy has SMILES only; the 3D coordinates are generated here."""
        from .databases import DatabaseIntegrationError, convert_smiles_to_sdf

        meta = _guard(local.entry, "chembl", identifier)
        try:
            return convert_smiles_to_sdf(meta.get("smiles") or "").encode("utf-8"), f"{meta['id']}.sdf"
        except DatabaseIntegrationError as exc:
            raise ValueError(f"Could not create an SDF file for {meta['id']}: {exc}") from exc


class OfflineManager(PublicDatabaseManager):
    """Installed databases only. Caches are its own and start over when an installed copy changes."""

    BROWSE = True             # an empty search lists the downloaded entries
    MAX_OFFSET = 10_000       # local: no upstream limit, but "Load more" stays a browse, not an export

    def __init__(self):  # deliberately not calling super(): that would create the online connectors
        self._connectors = {name: LocalConnector(name) for name in _INFO}
        self._signature: Any = None
        self._reset()

    def _reset(self) -> None:
        self._search_cache = _TTLCache(self.SEARCH_TTL_S, 128)
        self._meta_cache = _TTLCache(60, 128)  # short: "kept offline" can change

    @property
    def databases(self) -> Dict[str, DatabaseConnector]:
        found = _guard(local.installed)
        signature = sorted((name, p["id"], p.get("installed_at")) for name, packs in found.items() for p in packs)
        if signature != self._signature:
            self._signature = signature
            self._reset()
        return {name: self._connectors[name] for name in found if name in self._connectors}

    def _require(self, database: str) -> DatabaseConnector:
        name = str(database or "").strip().lower()
        connector = self.databases.get(name)
        if not connector:
            raise ValueError(f"{online_info(name).get('name') or name or 'This database'} is not installed on this server. "
                             "Switch to Online, or ask an administrator to download it in Model Library → Database.")
        return connector

    def get_available_databases(self) -> List[Dict]:
        available = self.databases
        found = _guard(local.installed)
        return [dict(describe(name), packs=[_pack_summary(p) for p in found.get(name, [])]) for name in _INFO if name in available]


def _pack_summary(row: Dict[str, Any]) -> Dict[str, Any]:
    """What the Offline view shows about one downloaded pack."""
    return {key: row.get(key) for key in ("id", "name", "entries", "bytes", "release", "installed_at")}


def online_info(database: str) -> Dict[str, Any]:
    return next((d for d in get_manager().get_available_databases() if d["id"] == database), {})


def describe(database: str) -> Dict[str, Any]:
    return {**online_info(database), **_INFO[database], "id": database, "local": True}


_offline: Optional[OfflineManager] = None
_lock = threading.Lock()


def offline_manager() -> OfflineManager:
    global _offline
    with _lock:
        if _offline is None:
            _offline = OfflineManager()
        return _offline


def clean_source(value: Any) -> str:
    source = str(value or "online").strip().lower()
    if source not in SOURCES:
        raise ValueError("source must be online or offline.")
    return source


def manager_for(source: str = "online", database: str = "") -> PublicDatabaseManager:
    """The manager that answers. Online also offers the databases that exist only as a local copy (ChEBI, GO, ClinVar)."""
    if source == "offline" or _INFO.get(str(database or "").strip().lower(), {}).get("localOnly"):
        return offline_manager()
    return get_manager()


def available(source: str = "online", online: Optional[PublicDatabaseManager] = None) -> Dict[str, Any]:
    """``{databases, message}``: what the view lists. ``message`` explains an empty offline list."""
    if source == "offline":
        try:
            databases = offline_manager().get_available_databases()
        except DatabaseUnavailable as exc:
            return {"databases": [], "message": str(exc)}
        return {"databases": databases, "message": "" if databases else
                "No database is installed on this server yet. An administrator can download some in Model Library → Database."}
    here = local.installed_quiet()
    rows = [dict(d, local=d["id"] in here and d["id"] in _INFO) for d in (online or get_manager()).get_available_databases()]
    rows += [describe(name) for name, info in _INFO.items() if info.get("localOnly") and name in here]
    return {"databases": rows, "message": ""}
