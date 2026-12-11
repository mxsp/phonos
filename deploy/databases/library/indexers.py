"""Turn downloaded database files into one searchable SQLite file per pack.

Every indexer is a generator over the source files that yields :class:`Entry` objects; :func:`build`
writes them. The schema is the same for all packs:

* ``entries``  id, title, taxon id, a small JSON ``meta`` for result cards, and the zlib-compressed record
* ``alias``    everything that names an entry exactly (accession, entry name, InChIKey, rs number, …)
* ``fts``      full text over names (column ``name``, ranked higher) and the rest (``text``)

Only the standard library is used. Source formats were checked against the real files on 2026-12-11.
"""
from __future__ import annotations

import gzip
import json
import re
import sqlite3
import tarfile
import zlib
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterable, Iterator, List, Optional

SCHEMA = """
PRAGMA journal_mode = OFF;
PRAGMA synchronous = OFF;
PRAGMA page_size = 8192;
CREATE TABLE entries (rid INTEGER PRIMARY KEY, id TEXT NOT NULL, title TEXT NOT NULL, taxid INTEGER, meta TEXT NOT NULL, data BLOB);
CREATE TABLE alias (key TEXT NOT NULL, rid INTEGER NOT NULL, PRIMARY KEY (key, rid)) WITHOUT ROWID;
CREATE VIRTUAL TABLE fts USING fts5(name, text, content='', tokenize="unicode61 remove_diacritics 2");
"""
BATCH = 2000


@dataclass
class Entry:
    id: str
    title: str
    meta: Dict
    data: bytes = b""
    taxid: Optional[int] = None
    aliases: List[str] = field(default_factory=list)
    name: str = ""          # searched first: names and gene symbols
    text: str = ""          # searched too: synonyms, organism, keywords
    full_text: bool = True  # False: exact lookups only (keeps very large tables small)


def key(value: str) -> str:
    """Normal form of an identifier: what is typed and what is stored must meet here."""
    return " ".join(str(value or "").split()).upper()


def _open(path: str):
    return gzip.open(path, "rt", encoding="utf-8", errors="replace") if path.endswith(".gz") \
        else open(path, encoding="utf-8", errors="replace")


def _clean(text: str, limit: int = 400) -> str:
    return " ".join(str(text or "").split())[:limit]


# --------------------------------------------------------------------------- UniProt flat file
_EVIDENCE = re.compile(r"\s*\{[^{}]*\}")


def _uniprot_entry(lines: List[str]) -> Optional[Entry]:
    entry_name, accessions, organism, taxid, gene, length, mass = "", [], "", None, "", None, None
    full, names, genes, keywords, function, in_function = "", [], [], [], "", False
    for line in lines:
        code, rest = line[:2], line[5:].rstrip()
        if code == "ID":
            parts = rest.split()
            entry_name = parts[0] if parts else ""
            m = re.search(r"(\d+) AA\.", rest)
            length = int(m.group(1)) if m else None
        elif code == "AC":
            accessions += [a.strip() for a in rest.split(";") if a.strip()]
        elif code == "DE":
            m = re.search(r"(Full|Short|EC)=([^;]+);", rest)
            if m:
                value = _EVIDENCE.sub("", m.group(2)).strip()
                names.append(value)
                if not full and m.group(1) == "Full":
                    full = value
        elif code == "GN":
            for m in re.finditer(r"(Name|Synonyms|OrderedLocusNames|ORFNames)=([^;]+);", rest):
                values = [_EVIDENCE.sub("", v).strip() for v in m.group(2).split(",")]
                genes += [v for v in values if v]
                if m.group(1) == "Name" and not gene and values:
                    gene = values[0]
        elif code == "OS":
            organism = (organism + " " + rest).strip()
        elif code == "OX":
            m = re.search(r"NCBI_TaxID=(\d+)", rest)
            taxid = int(m.group(1)) if m else taxid
        elif code == "KW":
            keywords += [_EVIDENCE.sub("", k).strip(" .") for k in rest.split(";") if k.strip(" .")]
        elif code == "CC":
            if rest.startswith("-!- "):
                in_function = rest.startswith("-!- FUNCTION:")
                rest = rest[len("-!- FUNCTION:"):] if in_function else ""
            elif rest.startswith("----"):
                in_function = False
            if in_function and len(function) < 600:
                function += " " + rest.strip()
        elif code == "SQ":
            m = re.search(r"(\d+) MW;", rest)
            mass = int(m.group(1)) if m else None
    if not accessions:
        return None
    organism = organism.rstrip(".")
    short = re.sub(r"\s*\(.*$", "", organism) or organism
    meta = {"entry_name": entry_name, "gene": gene, "organism": short, "sequence_length": length, "mass": mass,
            "reviewed": True, "description": _clean(re.sub(r"\.\s*\.", ".", _EVIDENCE.sub("", function))), "keywords": keywords[:12]}
    return Entry(id=accessions[0], title=full or entry_name, meta=meta, data="".join(lines).encode("utf-8"), taxid=taxid,
                 aliases=[entry_name, *accessions], name=" ".join([full, *genes, entry_name]),
                 text=" ".join([*names[1:], organism, *keywords]))


def uniprot(files: List[str]) -> Iterator[Entry]:
    with _open(files[0]) as handle:
        lines: List[str] = []
        for line in handle:
            lines.append(line)
            if line.startswith("//"):
                entry = _uniprot_entry(lines)
                lines = []
                if entry:
                    yield entry


def uniprot_fasta(record: str, entry_id: str) -> str:
    """The FASTA form of a flat-file record, with UniProt's usual header."""
    entry = _uniprot_entry(record.splitlines(keepends=True))
    _, _, after = record.partition("\nSQ ")
    sequence = re.sub(r"[^A-Z]", "", after.partition("\n")[2].partition("\n//")[0])
    m = entry.meta if entry else {}
    header = f">sp|{entry_id}|{m.get('entry_name') or entry_id} {entry.title if entry else ''}"
    if m.get("organism"):
        header += f" OS={m['organism']}"
    if entry and entry.taxid:
        header += f" OX={entry.taxid}"
    if m.get("gene"):
        header += f" GN={m['gene']}"
    return header + "\n" + "\n".join(sequence[i:i + 60] for i in range(0, len(sequence), 60)) + "\n"


# --------------------------------------------------------------------------- PDB
def _seqres(path: str) -> Iterator[tuple]:
    """``(pdb id, FASTA text, chains)`` per entry; the file is grouped by entry."""
    current, chunk, chains = "", [], []
    with _open(path) as handle:
        for line in handle:
            if line.startswith(">"):
                head, _, rest = line[1:].rstrip("\n").partition(" ")
                pdb_id, _, chain = head.partition("_")
                if pdb_id != current:
                    if current:
                        yield current, "".join(chunk), chains
                    current, chunk, chains = pdb_id, [], []
                m = re.match(r"mol:(\S+) length:(\d+)\s*(.*)", rest)
                chains.append({"chain": chain, "type": m.group(1), "length": int(m.group(2))} if m else {"chain": chain})
                name = f" {m.group(3)}" if m and m.group(3) else ""
                chunk.append(f">{pdb_id.upper()}_{chain}{name}\n")
            else:
                chunk.append(line)
    if current:
        yield current, "".join(chunk), chains


def pdb(files: List[str]) -> Iterator[Entry]:
    index: Dict[str, List[str]] = {}
    with _open(files[0]) as handle:
        for line in handle:
            parts = line.rstrip("\n").split("\t")
            if len(parts) >= 8 and re.fullmatch(r"[0-9][A-Za-z0-9]{3}", parts[0]):
                index[parts[0].upper()] = parts

    def entry(pdb_id: str, parts: List[str], fasta: str, chains: List[dict]) -> Entry:
        _, header, date, title, source, authors, resolution, method = (p.strip() for p in parts[:8])
        try:
            value = float(resolution.split(",")[0])
        except ValueError:
            value = None
        mm, dd, yy = (date.split("/") + ["", "", ""])[:3]
        year = f"{'19' if yy > '70' else '20'}{yy}" if len(yy) == 2 else yy
        meta = {"method": method or "X-RAY DIFFRACTION", "resolution": value, "organism": _clean(source.capitalize(), 160),
                "release_date": f"{year}-{mm}-{dd}" if year and mm and dd else "", "classification": header,
                "authors": _clean(authors, 200), "chains": len(chains),
                "sequence_length": max((c.get("length") or 0 for c in chains), default=0) or None}
        return Entry(id=pdb_id, title=_clean(title) or pdb_id, meta=meta, data=fasta.encode("utf-8"), aliases=[pdb_id],
                     name=f"{title} {pdb_id}", text=f"{header} {source} {authors} {method}")

    for pdb_id, fasta, chains in _seqres(files[1]):
        parts = index.pop(pdb_id.upper(), None)
        if parts:
            yield entry(pdb_id.upper(), parts, fasta, chains)
    for pdb_id, parts in index.items():  # entries without a sequence record
        yield entry(pdb_id, parts, "", [])


# --------------------------------------------------------------------------- AlphaFold DB archives
_AF_MEMBER = re.compile(r"(?:^|/)(AF-([A-Z0-9]+(?:-\d+)?)-F(\d+)-model_v\d+)\.(pdb|cif)\.gz$")


def _head(archive, member, size: int = 8192) -> str:
    """The first lines of a gzip member, without reading all of it."""
    archive.fileobj.seek(member.offset_data)
    try:
        return zlib.decompressobj(31).decompress(archive.fileobj.read(min(size, member.size))).decode("utf-8", "replace")
    except zlib.error:
        return ""


def _cif_value(text: str, item: str) -> str:
    m = re.search(rf"^{re.escape(item)}\s+(?:\"([^\"\n]*)\"|'([^'\n]*)'|(\S+))", text, re.M)
    value = next((g for g in m.groups() if g is not None), "") if m else ""
    return "" if value in ("?", ".") else value


def _af_meta(text: str, kind: str) -> Dict:
    if kind == "cif":
        plddt = _cif_value(text, "_ma_qa_metric_global.metric_value")
        return {"title": _cif_value(text, "_entity.pdbx_description"), "gene": _cif_value(text, "_ma_target_ref_db_details.gene_name"),
                "organism": _cif_value(text, "_ma_target_ref_db_details.organism_scientific"),
                "taxid": _cif_value(text, "_ma_target_ref_db_details.ncbi_taxonomy_id"),
                "entry_name": _cif_value(text, "_ma_target_ref_db_details.db_code"), "plddt": float(plddt) if plddt else None}
    compound = " ".join(line[10:80].strip() for line in text.splitlines() if line.startswith("COMPND"))
    source = " ".join(line[10:80].strip() for line in text.splitlines() if line.startswith("SOURCE"))
    pick = lambda pattern, s: (re.search(pattern, s) or [None, ""])[1].strip()  # noqa: E731
    return {"title": pick(r"MOLECULE: (.*?);", compound).capitalize(), "gene": pick(r"GENE: (.*?);", source + ";"),
            "organism": pick(r"ORGANISM_SCIENTIFIC: (.*?);", source).capitalize(), "taxid": pick(r"ORGANISM_TAXID: (\d+)", source),
            "entry_name": "", "plddt": None}


def alphafold(files: List[str]) -> Iterator[Entry]:
    """Index the archive in place: structures stay in the tar and are read by offset."""
    pending: Dict[str, Dict] = {}

    def finish(model: str) -> Entry:
        p = pending.pop(model)
        m = p["meta"]
        meta = {"gene": m["gene"], "organism": re.sub(r"\s*\(.*$", "", m["organism"]), "uniprot_id": p["accession"],
                "plddt": m["plddt"], "entry_name": m["entry_name"], "fragment": p["fragment"], "files": p["files"]}
        return Entry(id=p["accession"] if p["fragment"] == 1 else model, title=_clean(m["title"]) or p["accession"], meta=meta,
                     taxid=int(m["taxid"]) if m["taxid"] else None,
                     aliases=[model, re.sub(r"-model_v\d+$", "", model), m["entry_name"], *([p["accession"]] if p["fragment"] == 1 else [])],
                     name=f"{m['title']} {m['gene']} {m['entry_name']}", text=m["organism"])

    with tarfile.open(files[0], "r:") as archive:
        for member in archive:
            match = _AF_MEMBER.search(member.name)
            if not match or not member.isfile():
                archive.members = []
                continue
            model, accession, fragment, kind = match.groups()
            for other in [k for k in pending if k != model]:  # both files of a model are neighbours
                yield finish(other)
            p = pending.setdefault(model, {"accession": accession, "fragment": int(fragment), "files": {}, "meta": None})
            p["files"][kind] = [member.offset_data, member.size]
            if p["meta"] is None or kind == "cif":
                p["meta"] = _af_meta(_head(archive, member), kind)
            archive.members = []  # tarfile keeps every header otherwise (half a million of them)
    for model in list(pending):
        yield finish(model)


# --------------------------------------------------------------------------- compounds
def _number(value: str) -> Optional[float]:
    try:
        return round(float(value), 3)
    except (TypeError, ValueError):
        return None


def chebi(files: List[str]) -> Iterator[Entry]:
    with _open(files[0]) as handle:
        lines: List[str] = []
        for line in handle:
            if line.strip() != "$$$$":
                lines.append(line)
                continue
            record, lines = "".join(lines) + "$$$$\n", []
            fields = {m.group(1): m.group(2).strip() for m in re.finditer(r"^> +<([^>]+)>[^\n]*\n(.*?)\n(?=\n|\$\$\$\$)", record, re.S | re.M)}
            chebi_id = fields.get("ChEBI ID") or ""
            if not chebi_id.startswith("CHEBI:"):
                continue
            synonyms = list(dict.fromkeys(s.strip() for s in (fields.get("SYNONYM") or "").split(";") if s.strip()))
            cas = [c.strip() for c in (fields.get("CAS Registry Numbers") or "").split(";") if c.strip()]
            name = _clean(fields.get("ChEBI NAME"))
            meta = {"formula": _clean(fields.get("FORMULA"), 120), "molecular_weight": _number(fields.get("MASS", "")),
                    "smiles": fields.get("SMILES") or "", "inchikey": fields.get("INCHIKEY") or "", "synonyms": synonyms[:12],
                    "iupac_name": _clean((fields.get("IUPAC_NAME") or "").split(";")[0], 300), "cas": cas[:3],
                    "description": _clean(re.sub(r"<[^>]+>", "", fields.get("DEFINITION") or ""))}
            yield Entry(id=chebi_id, title=name or chebi_id, meta=meta, data=record.encode("utf-8"),
                        aliases=[chebi_id, chebi_id[6:], meta["inchikey"], *cas, name],
                        name=f"{name} {' '.join(synonyms)}", text=f"{meta['formula']} {meta['iupac_name']} {meta['description']}")


def chembl(files: List[str]) -> Iterator[Entry]:
    with _open(files[0]) as handle:
        columns = handle.readline().rstrip("\n").split("\t")
        if columns[:1] != ["chembl_id"]:
            raise ValueError("unexpected ChEMBL file format")
        for line in handle:
            row = dict(zip(columns, line.rstrip("\n").split("\t")))
            chembl_id, smiles, inchikey = row["chembl_id"], row.get("canonical_smiles") or "", row.get("standard_inchi_key") or ""
            # Long SMILES (peptides) are stored but not used as a lookup key.
            yield Entry(id=chembl_id, title=chembl_id, meta={"smiles": smiles, "inchikey": inchikey},
                        aliases=[chembl_id, inchikey, *(["SMILES:" + smiles] if len(smiles) <= 200 else [])], full_text=False)


# --------------------------------------------------------------------------- annotation
def go(files: List[str]) -> Iterator[Entry]:
    names: Dict[str, str] = {}
    for term in _obo_terms(files[0]):  # parents are shown by name
        names[term["id"][0]] = term["name"][0]
    for term in _obo_terms(files[0]):
        synonyms = [m.group(1) for s in term.get("synonym", []) if (m := re.match(r'"((?:[^"\\]|\\.)*)"', s))]
        definition = (re.match(r'"((?:[^"\\]|\\.)*)"', (term.get("def") or [""])[0]) or ["", ""])[1]
        parents = [p.split(" ! ")[0].strip() for p in term.get("is_a", [])]
        namespace = (term.get("namespace") or [""])[0].replace("_", " ")
        obsolete = (term.get("is_obsolete") or [""])[0] == "true"
        meta = {"namespace": namespace, "description": _clean(definition, 600), "synonyms": synonyms[:12], "obsolete": obsolete,
                "parents": [{"id": p, "name": names.get(p, "")} for p in parents[:12]]}
        yield Entry(id=term["id"][0], title=term["name"][0], meta=meta, data=term["raw"][0].encode("utf-8"),
                    aliases=[term["id"][0], *term.get("alt_id", []), term["name"][0]],
                    name=" ".join([term["name"][0], *synonyms]), text=f"{definition} {namespace}")


def _obo_terms(path: str) -> Iterator[Dict[str, List[str]]]:
    with _open(path) as handle:
        term: Optional[Dict[str, List[str]]] = None
        raw: List[str] = []
        for line in handle:
            if line.startswith("["):
                if term and term.get("id") and term.get("name"):
                    term["raw"] = ["".join(raw).rstrip() + "\n"]
                    yield term
                term, raw = ({} if line.strip() == "[Term]" else None), []
            if term is not None:
                raw.append(line)
                tag, sep, value = line.rstrip("\n").partition(": ")
                if sep:
                    term.setdefault(tag, []).append(value)
        if term and term.get("id") and term.get("name"):
            term["raw"] = ["".join(raw).rstrip() + "\n"]
            yield term


def clinvar(files: List[str]) -> Iterator[Entry]:
    with _open(files[0]) as handle:
        columns = handle.readline().lstrip("#").rstrip("\n").split("\t")
        at = {name: i for i, name in enumerate(columns)}
        need = ("Name", "GeneSymbol", "ClinicalSignificance", "PhenotypeList", "Assembly", "Chromosome", "VariationID")
        if any(n not in at for n in need):
            raise ValueError("unexpected ClinVar file format")
        for line in handle:
            row = line.rstrip("\n").split("\t")
            if len(row) < len(columns) or row[at["Assembly"]] != "GRCh38":
                continue
            get = lambda name: "" if row[at[name]] in ("-", "na", "-1") else row[at[name]]  # noqa: E731,B023
            conditions = [c for c in dict.fromkeys(get("PhenotypeList").replace(";", "|").split("|")) if c and c != "not provided"]
            variation, rs = row[at["VariationID"]], get("RS# (dbSNP)")
            meta = {"gene": get("GeneSymbol"), "significance": get("ClinicalSignificance"), "variant_type": get("Type"),
                    "conditions": conditions[:6], "review_status": get("ReviewStatus"), "chromosome": get("Chromosome"),
                    "start": get("Start"), "stop": get("Stop"), "rs": f"rs{rs}" if rs else "", "last_evaluated": get("LastEvaluated")}
            name = get("Name") or f"Variation {variation}"
            yield Entry(id=variation, title=_clean(name, 300), meta=meta, aliases=[variation, meta["rs"]],
                        name=f"{name} {meta['gene']}", text=f"{' '.join(conditions[:6])} {meta['significance']}")


INDEXERS: Dict[str, Callable[[List[str]], Iterable[Entry]]] = {
    "uniprot": uniprot, "pdb": pdb, "alphafold": alphafold, "chebi": chebi, "chembl": chembl, "go": go, "clinvar": clinvar}


def build(indexer: str, files: List[str], target: str, tick: Callable[[int], None] = lambda n: None) -> int:
    """Write the index; ``tick(entries so far)`` runs every ``BATCH`` entries and may raise to stop."""
    db = sqlite3.connect(target)
    count = 0
    try:
        db.executescript(SCHEMA)
        rows, aliases, texts = [], [], []

        def flush() -> None:
            db.executemany("INSERT INTO entries VALUES (?, ?, ?, ?, ?, ?)", rows)
            db.executemany("INSERT OR IGNORE INTO alias VALUES (?, ?)", aliases)
            db.executemany("INSERT INTO fts (rowid, name, text) VALUES (?, ?, ?)", texts)
            db.commit()
            rows.clear(), aliases.clear(), texts.clear()
            tick(count)

        for entry in INDEXERS[indexer](files):
            count += 1
            rows.append((count, entry.id, entry.title, entry.taxid, json.dumps(entry.meta, ensure_ascii=False, separators=(",", ":")),
                         zlib.compress(entry.data, 6) if entry.data else None))
            aliases += [(k, count) for k in {a if a.startswith("SMILES:") else key(a) for a in entry.aliases if a}]
            if entry.full_text:
                texts.append((count, entry.name, entry.text))
            if len(rows) >= BATCH:
                flush()
        flush()
        if not count:
            raise ValueError("the downloaded file has no entries")
        db.execute("INSERT INTO fts (fts) VALUES ('optimize')")
        db.commit()
    finally:
        db.close()
    return count
