"""More connectors for the Databases view: NCBI Protein, NCBI Nucleotide (GenBank/RefSeq) and ChEMBL.

Same interface as ``public_databases.py``, which registers them.  The NCBI connectors use the API key stored
under Copilot settings → Scientific databases when there is one (``service_keys``; the base class adds it).
"""

from __future__ import annotations

import re
import urllib.parse
from typing import Dict, List, Tuple

from .public_databases import DatabaseConnector, DatabaseUnavailable, _clean, _num

EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
CHEMBL = "https://www.ebi.ac.uk/chembl/api/data"
MAX_RESIDUES = 20_000_000        # larger records (whole chromosomes) are refused before the download
PREVIEW_RESIDUES = 20_000        # sequence shown in the details drawer

ACCESSION_RE = re.compile(r"^(?:[A-Z]{1,6}_?\d{5,12})(?:\.\d{1,3})?$", re.I)
CHEMBL_RE = re.compile(r"^CHEMBL\d{1,9}$", re.I)
PROTEIN_ACC_RE = re.compile(r"^(?:[ANXYW]P_\d{6,12}|[A-Z]{3}\d{5,7})(?:\.\d{1,3})?$", re.I)
NUCLEOTIDE_ACC_RE = re.compile(r"^(?:[NXA][CGMRTWZ]_\d{6,12}|[A-Z]{2}\d{6,8}|[A-Z]\d{5})(?:\.\d{1,3})?$", re.I)


_TAXA = {"human": "9606", "homo sapiens": "9606", "mouse": "10090", "rat": "10116", "zebrafish": "7955", "yeast": "4932",
         "ecoli": "562", "e. coli": "562", "viruses": "10239"}


class NCBIConnector(DatabaseConnector):
    """One Entrez sequence database: search, summary, FASTA and GenBank files."""

    default_format = "fasta"
    formats = ("fasta", "gb")
    entrez = ""
    unit = "aa"

    def __init__(self):
        super().__init__(self.label, EUTILS)

    def _json(self, tool: str, **params) -> Dict:
        response = self._request("GET", f"{EUTILS}/{tool}.fcgi", params={"db": self.entrez, "retmode": "json", **params})
        return response.json() if response is not None else {}

    def clean_filters(self, filters):
        value = str((filters or {}).get("organism") or "").strip().lower()
        value = _TAXA.get(value, value)
        return {"organism": value} if value.isdigit() and len(value) < 10 else {}

    def search_page(self, query, limit=20, offset=0, filters=None):
        filters = filters or {}
        exact = bool(ACCESSION_RE.match(query.strip()))
        term = f"{query.strip()}[Accession]" if exact else query.strip()
        if filters.get("organism") and not exact:
            term = f"({term}) AND txid{filters['organism']}[Organism:exp]"
        found = self._json("esearch", term=term, retstart=str(offset), retmax=str(limit), sort="relevance").get("esearchresult") or {}
        if found.get("ERROR"):
            raise DatabaseUnavailable(f"{self.name} could not read the query: {_clean(found['ERROR'], 160)}")
        ids = found.get("idlist") or []
        return {"results": [self._row(r) for r in self._summaries(ids)], "total": int(found.get("count") or 0), "exact": exact and len(ids) == 1}

    def _summaries(self, ids: List[str]) -> List[Dict]:
        if not ids:
            return []
        result = self._json("esummary", id=",".join(ids)).get("result") or {}
        return [result[uid] for uid in result.get("uids") or [] if isinstance(result.get(uid), dict) and not result[uid].get("error")]

    def _row(self, row: Dict) -> Dict:
        accession = row.get("accessionversion") or row.get("caption") or row.get("uid")
        return {
            "id": accession,
            "title": _clean(row.get("title"), 300) or accession,
            "organism": row.get("organism"),
            "sequence_length": row.get("slen"),
            "unit": self.unit,
            "molecule": row.get("biomol") if self.unit == "nt" else None,
            "source": row.get("sourcedb"),
            "release_date": str(row.get("updatedate") or "").replace("/", "-") or None,
            "database": self.name,
            "url": f"https://www.ncbi.nlm.nih.gov/{self.entrez}/{urllib.parse.quote(str(accession))}",
        }

    def _entry(self, identifier: str) -> Dict:
        rows = self._summaries([identifier])
        if not rows:
            raise LookupError(f"{self.name} has no record {identifier}.")
        return self._row(rows[0])

    def _efetch(self, identifier: str, rettype: str, **extra) -> str:
        response = self._request("GET", f"{EUTILS}/efetch.fcgi", ok_missing=True, timeout=120,
                                 params={"db": self.entrez, "id": identifier, "rettype": rettype, "retmode": "text", **extra})
        text = response.text if response is not None else ""
        if not text.lstrip().startswith((">", "LOCUS")):
            raise LookupError(f"{self.name} has no record {identifier}.")
        return text.strip() + "\n"

    def get_metadata(self, identifier: str) -> Dict:
        row = self._entry(identifier)
        if int(row.get("sequence_length") or 0) <= PREVIEW_RESIDUES:
            row["sequence"] = "".join(self._efetch(identifier, "fasta").splitlines()[1:]) if self.unit == "aa" else ""
        return row

    def fetch_file(self, identifier: str, file_format: str = None) -> Tuple[bytes, str]:
        style = "gb" if str(file_format or "").lower() in ("gb", "gbk", "genbank", "gp") else "fasta"
        row = self._entry(identifier)
        length = int(row.get("sequence_length") or 0)
        if length > MAX_RESIDUES:
            raise ValueError(f"{row['id']} is {length:,} {self.unit} long; records over {MAX_RESIDUES:,} cannot be imported. "
                             "Copilot's ncbi_fetch reads a range of it.")
        text = self._efetch(identifier, style if style == "fasta" else ("gp" if self.unit == "aa" else "gb"))
        return text.encode(), f"{row['id']}.{style}"


class NCBIProteinConnector(NCBIConnector):
    id, label, entrez, unit = "ncbi_protein", "NCBI Protein", "protein", "aa"


class NCBINucleotideConnector(NCBIConnector):
    id, label, entrez, unit = "ncbi_nucleotide", "NCBI Nucleotide", "nuccore", "nt"


class ChEMBLConnector(DatabaseConnector):
    """Drug-like molecules with development status: search by name, synonym or ChEMBL id."""

    id = "chembl"
    default_format = "sdf"
    formats = ("sdf", "smiles", "json")

    def __init__(self):
        super().__init__("ChEMBL", CHEMBL)

    def _row(self, item: Dict) -> Dict:
        props, structures = item.get("molecule_properties") or {}, item.get("molecule_structures") or {}
        ident = item.get("molecule_chembl_id")
        phase = _num(item.get("max_phase"))
        return {
            "id": ident,
            "title": item.get("pref_name") or ident,
            "description": item.get("molecule_type"),
            "formula": props.get("full_molformula"),
            "molecular_weight": _num(props.get("full_mwt")),
            "smiles": structures.get("canonical_smiles"),
            "xlogp": _num(props.get("alogp")),
            "max_phase": phase,
            "first_approval": item.get("first_approval"),
            "inchikey": structures.get("standard_inchi_key"),
            "database": "ChEMBL",
            "url": f"https://www.ebi.ac.uk/chembl/explore/compound/{ident}",
        }

    def _molecule(self, identifier: str) -> Dict:
        if not CHEMBL_RE.match(identifier):
            raise LookupError(f"'{identifier}' is not a ChEMBL id (CHEMBL25).")
        response = self._request("GET", f"{CHEMBL}/molecule/{identifier.upper()}.json")
        if response is None:
            raise LookupError(f"ChEMBL has no molecule {identifier.upper()}.")
        return response.json()

    def search_page(self, query, limit=20, offset=0, filters=None):
        text = query.strip()
        if CHEMBL_RE.match(text):
            try:
                return {"results": [self._row(self._molecule(text))], "total": 1, "exact": True}
            except LookupError:
                return {"results": [], "total": 0}
        response = self._request("GET", f"{CHEMBL}/molecule/search.json", params={"q": text, "limit": limit, "offset": offset},
                                 ok_missing=True)
        data = response.json() if response is not None else {}
        rows = [self._row(m) for m in data.get("molecules") or []]
        return {"results": rows, "total": int((data.get("page_meta") or {}).get("total_count") or len(rows))}

    def get_metadata(self, identifier: str) -> Dict:
        item = self._molecule(identifier)
        props = item.get("molecule_properties") or {}
        row = self._row(item)
        synonyms = list(dict.fromkeys(s.get("molecule_synonym") for s in item.get("molecule_synonyms") or [] if s.get("molecule_synonym")))
        row.update({
            "tpsa": _num(props.get("psa")), "h_bond_donor_count": props.get("hbd"), "h_bond_acceptor_count": props.get("hba"),
            "qed": _num(props.get("qed_weighted")), "ro5_violations": props.get("num_ro5_violations"),
            "synonyms": synonyms[:15], "atc_codes": item.get("atc_classifications") or [],
            "black_box_warning": "yes" if item.get("black_box_warning") else None,
            "withdrawn": "yes" if item.get("withdrawn_flag") else None,
        })
        return row

    def fetch_file(self, identifier: str, file_format: str = None) -> Tuple[bytes, str]:
        ident = identifier.upper()
        item = self._molecule(ident)
        style = str(file_format or "sdf").lower()
        structures = item.get("molecule_structures") or {}
        if style == "json":
            import json

            return json.dumps(item, indent=1).encode(), f"{ident}.json"
        if style in ("smiles", "smi"):
            if not structures.get("canonical_smiles"):
                raise LookupError(f"{ident} has no structure in ChEMBL ({item.get('molecule_type') or 'not a small molecule'}).")
            return f"{structures['canonical_smiles']}\t{ident}\n".encode(), f"{ident}.smi"
        if not structures.get("molfile"):
            raise LookupError(f"{ident} has no structure in ChEMBL ({item.get('molecule_type') or 'not a small molecule'}).")
        return (structures["molfile"].rstrip("\n") + f"\n> <chembl_id>\n{ident}\n\n$$$$\n").encode(), f"{ident}.sdf"


CONNECTORS = (NCBIProteinConnector, NCBINucleotideConnector, ChEMBLConnector)

_ORGANISMS = {"key": "organism", "type": "select", "label": "Organism",
              "options": [{"value": "", "label": "Any organism"}, {"value": "9606", "label": "Human"},
                          {"value": "10090", "label": "Mouse"}, {"value": "10116", "label": "Rat"},
                          {"value": "7955", "label": "Zebrafish"}, {"value": "4932", "label": "Yeast"},
                          {"value": "562", "label": "E. coli"}, {"value": "10239", "label": "Viruses"}]}
_SEQUENCE_FORMATS = [{"id": "fasta", "label": "FASTA"}, {"id": "gb", "label": "GenBank"}]

DATABASES_INFO_MORE = [
    {
        "id": "ncbi_protein", "name": "NCBI Protein", "shortName": "NCBI Protein", "color": "#0ea5e9",
        "description": "Protein sequences from RefSeq, GenBank and other sources, with annotation.",
        "searchPlaceholder": "Protein, gene or accession (NP_000537.3)…",
        "exampleQueries": ["NP_000537.3", "Cas9 Streptococcus pyogenes", "spike glycoprotein"],
        "idFormat": "accession such as NP_000537.3", "formats": _SEQUENCE_FORMATS, "defaultFormat": "fasta",
        "filters": [_ORGANISMS],
    },
    {
        "id": "ncbi_nucleotide", "name": "NCBI Nucleotide (GenBank)", "shortName": "GenBank", "color": "#14b8a6",
        "description": "Genes, transcripts, plasmids and genomes from GenBank and RefSeq.",
        "searchPlaceholder": "Gene, organism, plasmid or accession (NM_000546.6)…",
        "exampleQueries": ["NM_000546.6", "NC_045512.2", "pUC19", "TP53 mRNA"],
        "idFormat": "accession such as NM_000546.6", "formats": _SEQUENCE_FORMATS, "defaultFormat": "fasta",
        "filters": [_ORGANISMS],
    },
    {
        "id": "chembl", "name": "ChEMBL", "shortName": "ChEMBL", "color": "#ec4899",
        "description": "Bioactive molecules and drugs with properties and development status (EMBL-EBI).",
        "searchPlaceholder": "Compound or drug name, or ChEMBL id (CHEMBL941)…",
        "exampleQueries": ["imatinib", "CHEMBL941", "caffeine"],
        "idFormat": "ChEMBL id such as CHEMBL941",
        "formats": [{"id": "sdf", "label": "SDF (2D)"}, {"id": "smiles", "label": "SMILES"}, {"id": "json", "label": "JSON"}],
        "defaultFormat": "sdf", "filters": [],
    },
]


def detect_more(text: str) -> List[Dict]:
    """Identifiers that belong to these databases (RefSeq accessions with a prefix, ChEMBL ids)."""
    upper = (text or "").strip().upper()
    if CHEMBL_RE.match(upper):
        return [{"database": "chembl", "id": upper, "kind": "ChEMBL id"}]
    if "_" in upper and PROTEIN_ACC_RE.match(upper):
        return [{"database": "ncbi_protein", "id": upper, "kind": "RefSeq protein"}]
    if "_" in upper and NUCLEOTIDE_ACC_RE.match(upper):
        return [{"database": "ncbi_nucleotide", "id": upper, "kind": "RefSeq sequence"}]
    return []
