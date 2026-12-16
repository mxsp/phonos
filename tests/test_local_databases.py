"""Model Library -> Database: the container's server and indexers, and the way Phonos drives them.

Nothing is downloaded: small made-up files in the format of each source are served by a local HTTP server.

    .venv/bin/python -m pytest tests/test_local_databases.py -q
"""
import gzip
import hashlib
import importlib.util
import io
import json
import os
import sys
import tarfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
RECIPE = os.path.join(ROOT, "deploy/databases/library")
sys.path.insert(0, ROOT)

from tests.test_container_manager import FakeDocker, _client, flask_app  # noqa: E402,F401
from phonos_app.helpers import container_manager as cm  # noqa: E402
from phonos_app.helpers import library_storage, library_templates, resource_guard  # noqa: E402
from phonos_app.helpers import local_connectors as lc  # noqa: E402
from phonos_app.helpers import local_databases as local  # noqa: E402

GB = 10 ** 9

# --------------------------------------------------------------------------- made-up source files
UNIPROT = """ID   HBA_HUMAN               Reviewed;          20 AA.
AC   P69905; P01922;
DE   RecName: Full=Hemoglobin subunit alpha {ECO:0000305};
DE   AltName: Full=Alpha-globin;
GN   Name=HBA1 {ECO:1}; Synonyms=HBA2;
OS   Homo sapiens (Human).
OX   NCBI_TaxID=9606;
CC   -!- FUNCTION: Involved in oxygen transport from the lung to the various
CC       peripheral tissues. {ECO:0000269}.
CC   -!- SUBUNIT: Heterotetramer.
KW   Heme; Iron; Transport.
SQ   SEQUENCE   20 AA;  15257 MW;  15E13666573BBBAE CRC64;
     MVLSPADKTN VKAAWGKVGA
//
ID   HBA_MOUSE               Reviewed;          10 AA.
AC   P01942;
DE   RecName: Full=Hemoglobin subunit alpha;
GN   Name=Hba;
OS   Mus musculus (Mouse).
OX   NCBI_TaxID=10090;
KW   Heme.
SQ   SEQUENCE   10 AA;  1111 MW;  AAAA CRC64;
     MVLSGEDKSN
//
"""
ENTRIES = ("IDCODE, HEADER, ACCESSION DATE, COMPOUND, SOURCE, AUTHOR LIST, RESOLUTION, EXPERIMENT TYPE (IF NOT X-RAY)\n------- ----\n"
           "4HHB\tOXYGEN TRANSPORT\t03/07/84\tTHE CRYSTAL STRUCTURE OF HUMAN DEOXYHAEMOGLOBIN\tHomo sapiens\tFermi, G.\t1.74\tX-RAY DIFFRACTION\n"
           "1XYZ\tHYDROLASE\t06/02/95\tA COMMON PROTEIN FOLD\tClostridium\tBlow, D.\tNOT\tSOLUTION NMR\n")
SEQRES = ">4hhb_A mol:protein length:4  HEMOGLOBIN ALPHA\nVLSP\n>4hhb_B mol:protein length:3  HEMOGLOBIN BETA\nVHL\n"
CHEBI = """CHEBI:27732
  Marvin  0

  1  0  0  0  0  0            999 V2000
    0.0000    0.0000    0.0000 C   0  0
M  END

> <ChEBI ID>
CHEBI:27732

> <ChEBI NAME>
caffeine

> <DEFINITION>
A <i>trimethylxanthine</i>.

> <MASS>
194.1906

> <FORMULA>
C8H10N4O2

> <SMILES>
CN1C=NC2=C1C(=O)N(C)C(=O)N2C

> <INCHIKEY>
RYYVLZVUVIJVGH-UHFFFAOYSA-N

> <SYNONYM>
theine;guaranine

> <CAS Registry Numbers>
58-08-2

$$$$
"""
CHEMREPS = ("chembl_id\tcanonical_smiles\tstandard_inchi\tstandard_inchi_key\n"
            "CHEMBL25\tCC(=O)Oc1ccccc1C(=O)O\tInChI=1S/x\tBSYNRYMUTXBXSQ-UHFFFAOYSA-N\n")
OBO = """format-version: 1.2

[Term]
id: GO:0008150
name: biological_process
namespace: biological_process
def: "Any process." [GOC:x]

[Term]
id: GO:0006915
name: apoptotic process
namespace: biological_process
alt_id: GO:0006917
def: "A programmed cell death process." [GOC:y]
synonym: "programmed cell death by apoptosis" EXACT []
is_a: GO:0008150 ! biological_process

[Typedef]
id: part_of
name: part of
"""
CLINVAR_COLUMNS = ["#AlleleID", "Type", "Name", "GeneID", "GeneSymbol", "HGNC_ID", "ClinicalSignificance", "ClinSigSimple", "LastEvaluated",
                   "RS# (dbSNP)", "PhenotypeList", "Assembly", "Chromosome", "Start", "Stop", "ReviewStatus", "VariationID"]


def _clinvar():
    row = lambda asm, start: ["1", "single nucleotide variant", "NM_000518.5(HBB):c.20A>T (p.Glu7Val)", "3043", "HBB", "-", "Pathogenic", "1",  # noqa: E731
                              "Dec 17, 2024", "334", "Sickle cell disease|not provided", asm, "11", start, start, "criteria provided", "15333"]
    return "\n".join("\t".join(r) for r in (CLINVAR_COLUMNS, row("GRCh37", "5248232"), row("GRCh38", "5227002"))) + "\n"


def _af_tar():
    cif = ("data_AF-P69905-F1\n_entity.pdbx_description         \"Hemoglobin subunit alpha\"\n_ma_qa_metric_global.metric_value 98.06\n"
           "_ma_target_ref_db_details.db_code                      HBA_HUMAN\n_ma_target_ref_db_details.gene_name                    HBA1\n"
           "_ma_target_ref_db_details.ncbi_taxonomy_id             9606\n_ma_target_ref_db_details.organism_scientific          \"Homo sapiens (Human)\"\n")
    pdb = ("TITLE     ALPHAFOLD MONOMER V2.0 PREDICTION FOR SECOND PROTEIN (Q11111)\nCOMPND    MOL_ID: 1;\nCOMPND   2 MOLECULE: SECOND PROTEIN;\n"
           "SOURCE    MOL_ID: 1;\nSOURCE   2 ORGANISM_SCIENTIFIC: MUS MUSCULUS;\nSOURCE   3 ORGANISM_TAXID: 10090\nATOM      1\n")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, text in (("AF-P69905-F1-model_v6.cif.gz", cif), ("AF-P69905-F1-model_v6.pdb.gz", "HEADER x\nATOM      1  N\n"),
                           ("README", "x"), ("AF-Q11111-F1-model_v6.pdb.gz", pdb), ("AF-Q99999-F2-model_v6.pdb.gz", pdb)):
            data = gzip.compress(text.encode()) if name.endswith(".gz") else text.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


FILES = {
    "uniprot_sprot.dat.gz": gzip.compress(UNIPROT.encode()), "entries.idx": ENTRIES.encode(), "pdb_seqres.txt.gz": gzip.compress(SEQRES.encode()),
    "chebi_3_stars.sdf.gz": gzip.compress(CHEBI.encode()), "chembl_37_chemreps.txt.gz": gzip.compress(CHEMREPS.encode()),
    "go-basic.obo": OBO.encode(), "variant_summary.txt.gz": gzip.compress(_clinvar().encode()),
    "UP000000625_83333_ECOLI_v6.tar": _af_tar(), "UP000002311_559292_YEAST_v6.tar": _af_tar(),
}


class Source:
    """The "internet": serves FILES with ranges and checksums; can be slow, broken or damaged on request."""

    def __init__(self):
        self.files = dict(FILES)
        self.ranges, self.cut, self.gate, self.reached = [], {}, None, threading.Event()
        self.checksums = True
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                name = self.path.rsplit("/", 1)[-1]
                text = outer.checksum_file(name)
                data = text.encode() if text is not None else outer.files.get(name)
                if data is None:
                    self.send_error(404)
                    return
                start = 0
                if self.headers.get("Range") and self.headers.get("If-Range") == '"v1"':
                    start = int(self.headers["Range"][6:].rstrip("-"))
                    outer.ranges.append((name, start))
                body = data[start:]
                self.send_response(206 if start else 200)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("ETag", '"v1"')
                self.send_header("Last-Modified", "Wed, 04 Nov 2026 18:00:00 GMT")
                self.end_headers()
                stop = outer.cut.pop(name, None)
                if stop is not None:  # the connection breaks in the middle
                    self.wfile.write(body[:stop])
                    self.wfile.flush()
                    self.connection.close()
                    return
                if outer.gate and text is None:
                    self.wfile.write(body[:10])
                    self.wfile.flush()
                    outer.reached.set()
                    outer.gate.wait(10)
                    body = body[10:]
                try:
                    self.wfile.write(body)
                except OSError:
                    pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def checksum_file(self, name):
        if not self.checksums:
            return "nothing here" if name in ("RELEASE.metalink", "checksums.txt", "variant_summary.txt.gz.md5") else None
        if name == "RELEASE.metalink":
            return (f'<file name="other.gz"><hash type="md5">{"0" * 32}</hash></file><file name="uniprot_sprot.dat.gz"><size>1</size>'
                    f'<verification><hash type="md5">{hashlib.md5(FILES["uniprot_sprot.dat.gz"]).hexdigest()}</hash></verification></file>')
        if name == "checksums.txt":
            return f"SHA256\tfile\n\n{hashlib.sha256(FILES['chembl_37_chemreps.txt.gz']).hexdigest()}\tchembl_37_chemreps.txt.gz\n"
        if name == "variant_summary.txt.gz.md5":
            return f"{hashlib.md5(FILES['variant_summary.txt.gz']).hexdigest()}  /am/x/variant_summary.txt.gz\n"
        return None


@pytest.fixture()
def source():
    s = Source()
    yield s
    if s.gate:
        s.gate.set()
    s.server.shutdown()
    s.server.server_close()


@pytest.fixture()
def srv(tmp_path, monkeypatch, source):
    """The container's server.py, loaded fresh, with its downloads pointed at the fake source."""
    monkeypatch.setenv("PHONOS_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("PHONOS_LOCALDB_TOKEN", "secret-token")
    monkeypatch.syspath_prepend(RECIPE)
    spec = importlib.util.spec_from_file_location("localdb_server", os.path.join(RECIPE, "server.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    real_open = urllib.request.build_opener(urllib.request.ProxyHandler({})).open

    def fake_get(url, headers=None, timeout=60):
        mod._check_url(url)  # the real address must still be an allowed one
        local_url = f"http://127.0.0.1:{source.port}/{url.rsplit('/', 1)[-1]}"
        return real_open(urllib.request.Request(local_url, headers=headers or {}), timeout=timeout)

    monkeypatch.setattr(mod, "_get", fake_get)
    monkeypatch.setattr(mod, "MIN_FREE", 0)
    server = mod.serve(0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    mod.port = server.server_address[1]
    yield mod
    server.shutdown()
    server.server_close()
    sys.modules.pop("indexers", None)


def _done(mod, pack, timeout=15):
    end = time.time() + timeout
    while time.time() < end:
        job = mod.JOBS[pack]
        if job.state not in mod.BUSY:
            return job
        time.sleep(0.02)
    raise AssertionError(f"{pack} did not finish: {mod.JOBS[pack].public()}")


def _install(mod, *packs):
    for pack in packs:
        mod.install(pack, None)
        job = _done(mod, pack)
        assert job.state == "ready", job.error


# --------------------------------------------------------------------------- catalog
def test_catalog_is_complete_and_only_uses_allowed_https_hosts(srv):
    import indexers

    ids = [p["id"] for p in srv.CATALOG["packs"]]
    assert len(ids) == len(set(ids)) == 10
    for p in srv.CATALOG["packs"]:
        for f in p["files"]:
            srv._check_url(f["url"])
            if f.get("checksum"):
                srv._check_url(f["checksum"]["url"])
        assert p["indexer"] in indexers.INDEXERS and p["database"] in srv.FORMATS and p["database"] in lc._INFO
        assert p["peak_bytes"] >= p["disk_bytes"] > 0 and p["download_bytes"] > 0 and p["license"] and p["license_url"].startswith("https://")
    for bad in ("http://ftp.ebi.ac.uk/x", "https://evil.example/x", "file:///etc/passwd", "https://ftp.ebi.ac.uk.evil.example/"):
        with pytest.raises(ValueError):
            srv._check_url(bad)


# --------------------------------------------------------------------------- every format
def test_uniprot(srv):
    _install(srv, "uniprot_sprot")
    page = srv.search("uniprot", "hemoglobin alpha", 10, 0, None)
    assert page["total"] == 2 and {r["id"] for r in page["results"]} == {"P69905", "P01942"}
    assert [r["id"] for r in srv.search("uniprot", "hemoglobin", 10, 0, 10090)["results"]] == ["P01942"]
    for exact in ("P69905", "p01922", "HBA_HUMAN"):
        page = srv.search("uniprot", exact, 10, 0, None)
        assert page["exact"] and page["results"][0]["id"] == "P69905", exact
    e = srv.entry("uniprot", "P69905")
    assert (e["title"], e["gene"], e["organism"], e["sequence_length"], e["mass"]) == ("Hemoglobin subunit alpha", "HBA1", "Homo sapiens", 20, 15257)
    assert e["sequence"] == "MVLSPADKTNVKAAWGKVGA" and e["description"].startswith("Involved in oxygen transport") and "ECO" not in json.dumps(e)
    fasta, name = srv.file("uniprot", "P69905", "fasta")
    assert fasta.decode() == ">sp|P69905|HBA_HUMAN Hemoglobin subunit alpha OS=Homo sapiens OX=9606 GN=HBA1\nMVLSPADKTNVKAAWGKVGA\n" and name == "P69905.fasta"
    assert srv.file("uniprot", "P69905", "txt")[0].decode() == UNIPROT.split("//\n")[0] + "//\n"


def test_pdb_catalogue_and_kept_structures(srv):
    _install(srv, "pdb_index")
    hit = srv.search("pdb", "deoxyhaemoglobin", 10, 0, None)["results"][0]
    assert (hit["id"], hit["resolution"], hit["release_date"], hit["chains"], hit["offline_formats"]) == ("4HHB", 1.74, "1984-03-07", 2, ["fasta"])
    nmr = srv.entry("pdb", "1xyz")
    assert nmr["method"] == "SOLUTION NMR" and nmr["resolution"] is None and nmr["organism"] == "Clostridium"
    assert srv.file("pdb", "4HHB", "fasta")[0].decode().startswith(">4HHB_A HEMOGLOBIN ALPHA\nVLSP\n>4HHB_B")
    with pytest.raises(srv.NotFound, match="Keep offline"):
        srv.file("pdb", "4HHB", "pdb")
    srv.keep("4HHB", "pdb", b"ATOM 1")
    assert srv.file("pdb", "4hhb", "pdb") == (b"ATOM 1", "4HHB.pdb")
    assert srv.entry("pdb", "4HHB")["offline_formats"] == ["fasta", "pdb"] and srv.status()["kept_structures"] == 1
    for bad in ("../../x", "ABCD", "4HHBX"):
        with pytest.raises(ValueError):
            srv.keep(bad, "pdb", b"x")
    srv.unkeep("4HHB")
    assert srv.status()["kept_structures"] == 0


def test_alphafold_reads_structures_out_of_the_archive(srv):
    _install(srv, "afdb_ecoli")
    hit = srv.search("alphafold", "HBA1", 10, 0, None)["results"][0]
    assert (hit["id"], hit["plddt"], hit["organism"], hit["uniprot_id"]) == ("P69905", 98.06, "Homo sapiens", "P69905") and "files" not in hit
    assert srv.search("alphafold", "AF-P69905-F1", 5, 0, None)["exact"]
    assert srv.file("alphafold", "P69905", "pdb") == (b"HEADER x\nATOM      1  N\n", "AF-P69905-F1.pdb")
    assert srv.file("alphafold", "P69905", "cif")[0].startswith(b"data_AF-P69905-F1")
    second = srv.entry("alphafold", "Q11111")  # only a PDB file: details come from its header
    assert second["title"] == "Second protein" and second["organism"] == "Mus musculus"
    with pytest.raises(srv.NotFound, match="not as cif"):
        srv.file("alphafold", "Q11111", "cif")
    assert srv.file("alphafold", "AF-Q99999-F2", "pdb")[1] == "AF-Q99999-F2-model_v6.pdb"  # a later fragment keeps its own name


def test_compounds(srv):
    _install(srv, "chebi", "chembl")
    for q in ("caffeine", "theine", "CHEBI:27732", "27732", "58-08-2", "RYYVLZVUVIJVGH-UHFFFAOYSA-N", "C8H10N4O2", "caff"):
        assert [r["id"] for r in srv.search("chebi", q, 5, 0, None)["results"]] == ["CHEBI:27732"], q
    e = srv.entry("chebi", "CHEBI:27732")
    assert e["molecular_weight"] == 194.191 and e["description"] == "A trimethylxanthine." and e["synonyms"] == ["theine", "guaranine"]
    assert srv.file("chebi", "CHEBI:27732", "mol")[0].endswith(b"M  END\n") and srv.file("chebi", "CHEBI:27732", "sdf")[1] == "CHEBI_27732.sdf"
    for q in ("CHEMBL25", "BSYNRYMUTXBXSQ-UHFFFAOYSA-N", "CC(=O)Oc1ccccc1C(=O)O"):
        assert srv.search("chembl", q, 5, 0, None)["total"] == 1, q
    assert srv.search("chembl", "aspirin", 5, 0, None)["total"] == 0  # no names in this file
    assert srv.file("chembl", "CHEMBL25", "smiles")[0] == b"CC(=O)Oc1ccccc1C(=O)O CHEMBL25\n"


def test_annotation(srv):
    _install(srv, "go", "clinvar")
    for q in ("apoptotic", "GO:0006915", "GO:0006917", "programmed death"):
        assert srv.search("go", q, 5, 0, None)["results"][0]["id"] == "GO:0006915", q
    e = srv.entry("go", "GO:0006915")
    assert e["parents"] == [{"id": "GO:0008150", "name": "biological_process"}] and e["namespace"] == "biological process"
    assert srv.file("go", "GO:0006915", "txt")[0].startswith(b"[Term]\nid: GO:0006915\n")
    assert srv.status()["packs"][[p["id"] for p in srv.CATALOG["packs"]].index("go")]["entries"] == 2  # the typedef is not a term
    for q in ("HBB pathogenic", "rs334", "15333", "sickle cell"):
        page = srv.search("clinvar", q, 5, 0, None)
        assert page["total"] == 1 and page["results"][0]["start"] == "5227002", q  # GRCh38 only, once
    assert page["results"][0]["conditions"] == ["Sickle cell disease"]


def test_two_packs_of_one_database_are_one_list(srv):
    _install(srv, "afdb_ecoli", "afdb_yeast")
    page = srv.search("alphafold", "protein", 10, 0, None)
    ids = [r["id"] for r in page["results"]]
    assert len(ids) == len(set(ids)) and "Q11111" in ids


def test_empty_search_lists_every_entry(srv):
    _install(srv, "afdb_ecoli")
    everything = srv.search("alphafold", "", 100, 0, None)
    ids = [r["id"] for r in everything["results"]]
    assert everything["total"] == len(ids) == len(set(ids)) > 1 and {r["pack"] for r in everything["results"]} == {"afdb_ecoli"}
    first = srv.search("alphafold", "", 1, 0, None)
    assert [r["id"] for r in first["results"]] == ids[:1] and first["total"] == everything["total"]
    assert [r["id"] for r in srv.search("alphafold", "", 100, 1, None)["results"]] == ids[1:]
    assert srv.search("alphafold", "", 100, 0, 1)["total"] == 0  # the organism filter applies


def test_search_text_is_never_an_operator(srv):
    _install(srv, "chebi")
    for q in ('"', "a AND", "NEAR(", "x* OR y", "name:caffeine", "'; DROP TABLE entries; --", "%", "()", "\\", "caffeine" * 60):
        srv.search("chebi", q, 5, 0, None)  # no exception
    assert srv.search("chebi", "caffeine", 5, 0, None)["total"] == 1


# --------------------------------------------------------------------------- downloads that go wrong
def test_interrupted_download_continues_where_it_stopped(srv, source, monkeypatch):
    monkeypatch.setattr(srv, "CHUNK", 64)
    source.cut["chebi_3_stars.sdf.gz"] = 128
    _install(srv, "chebi")
    assert source.ranges and source.ranges[0][0] == "chebi_3_stars.sdf.gz" and 0 < source.ranges[0][1] <= 128
    assert srv.search("chebi", "caffeine", 5, 0, None)["total"] == 1


def test_damaged_file_is_rejected_and_the_old_copy_stays(srv, source):
    _install(srv, "uniprot_sprot")
    before = srv._current("uniprot_sprot")
    source.files["uniprot_sprot.dat.gz"] = gzip.compress(b"something else")
    srv.install("uniprot_sprot", None)
    job = _done(srv, "uniprot_sprot")
    assert job.state == "failed" and "checksum" in job.error
    assert srv._current("uniprot_sprot") == before and srv.search("uniprot", "P69905", 5, 0, None)["total"] >= 1
    # No checksum is published for ChEBI: a file that is not what it should be is still refused.
    source.files["chebi_3_stars.sdf.gz"] = b"<html>maintenance</html>"
    srv.install("chebi", None)
    job = _done(srv, "chebi")
    assert job.state == "failed" and not srv._current("chebi") and "chebi_3_stars.sdf.gz" not in os.listdir(srv._work_dir("chebi"))


def test_missing_checksum_is_an_error_not_a_pass(srv, source):
    source.checksums = False
    srv.install("clinvar", None)
    job = _done(srv, "clinvar")
    assert job.state == "failed" and "no longer publishes a checksum" in job.error


def test_update_replaces_the_old_copy(srv, source):
    _install(srv, "go")
    first = srv._current("go")
    source.files["go-basic.obo"] = OBO.replace("apoptotic process", "renamed process").encode()
    time.sleep(0.01)
    _install(srv, "go")
    assert srv._current("go") != first and not os.path.exists(first)
    assert srv.entry("go", "GO:0006915")["title"] == "renamed process"
    assert os.listdir(os.path.join(srv.DATA, "work")) == []


def test_cancel_keeps_the_partial_file_and_queue_order(srv, source):
    source.gate = threading.Event()
    srv.install("chebi", None)
    assert source.reached.wait(5)
    srv.install("go", None)
    assert srv.JOBS["go"].state == "queued"
    with pytest.raises(ValueError, match="already"):
        srv.install("chebi", None)
    with pytest.raises(ValueError, match="cancel"):
        srv.remove("chebi")
    assert srv.cancel("go") and srv.JOBS["go"].state == "cancelled"
    assert srv.cancel("chebi")
    source.gate.set()
    assert _done(srv, "chebi").state == "cancelled"
    assert not srv._current("chebi") and not srv.cancel("chebi")


def test_budget_stops_a_download_before_the_disk_fills(srv, source):
    source.files["go-basic.obo"] = OBO.encode() + b"\n" * 300_000
    srv.install("go", 1000)
    job = _done(srv, "go")
    assert job.state == "failed" and "disk space" in job.error and not srv._current("go")


def test_remove_deletes_the_files(srv):
    _install(srv, "go")
    srv.remove("go")
    with pytest.raises(srv.NotFound, match="not installed"):
        srv.search("go", "x1", 5, 0, None)
    assert not os.path.exists(srv._pack_dir("go"))


# --------------------------------------------------------------------------- HTTP: token
def _http(mod, method, path, token="secret-token", body=None):
    req = urllib.request.Request(f"http://127.0.0.1:{mod.port}{path}", method=method, data=body, headers={"X-Phonos-Token": token})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def test_http_needs_the_token(srv):
    assert _http(srv, "GET", "/health", token="")[0] == 200
    for method, path in (("GET", "/v1/status"), ("POST", "/v1/packs/go/install"), ("DELETE", "/v1/packs/go"), ("GET", "/v1/db/go/search?q=xx"),
                         ("PUT", "/v1/db/pdb/file/4HHB?format=pdb")):
        for token in ("", "wrong", "secret-toke"):
            assert _http(srv, method, path, token, b"" if method != "GET" else None)[0] == 401, (method, path, token)
    assert srv.JOBS == {}
    assert _http(srv, "GET", "/v1/status")[0] == 200
    assert _http(srv, "GET", "/v1/packs/nope")[0] == 404 and _http(srv, "GET", "/v1/db/nope/search?q=x")[0] == 404
    assert _http(srv, "GET", "/v1/db/go/search?q=xx&limit=abc")[0] == 400


# --------------------------------------------------------------------------- Phonos side
@pytest.fixture()
def docker(monkeypatch, tmp_path, srv):
    """Fake Docker whose "container" is the server above."""
    fake = FakeDocker()
    real = fake.request

    def request(method, path, params=None, body=None, timeout=None):
        if path == "/info":
            return 200, json.dumps({"MemTotal": 8 * 1024 ** 3, "NCPU": 4, "DockerRootDir": str(tmp_path)}).encode()
        if path == "/containers/create":  # the generated token is the one the running server knows
            env = body["Env"]
            body["Env"] = ["PHONOS_LOCALDB_TOKEN=secret-token" if e.startswith("PHONOS_LOCALDB_TOKEN=") else e for e in env]
            fake.generated = [e for e in env if e.startswith("PHONOS_LOCALDB_TOKEN=")][0]
        return real(method, path, params, body, timeout)

    fake.request = request
    monkeypatch.setenv("PHONOS_LOCALDB_PORT", str(srv.port))
    monkeypatch.setattr(local.autostart, "_path", lambda: str(tmp_path / "autostart.json"))
    monkeypatch.setattr(resource_guard, "check_local", lambda *a, **k: None)
    fake.usable = 40 * GB
    monkeypatch.setattr(library_storage, "usage", lambda folder="": {
        "free_bytes": fake.usable + 4 * GB, "total_bytes": 100 * GB, "limited_by": "C:", "usable_bytes": fake.usable, "reserve_bytes": 4 * GB})
    cm.set_client(fake)
    cm._JOBS.clear()
    local.forget_cache()
    monkeypatch.setattr(local, "CACHE_S", 0)
    monkeypatch.setattr(lc, "_offline", None)
    yield fake
    cm.set_client(None)
    cm._JOBS.clear()
    local.forget_cache()


def _setup(srv, *packs):
    for pack in packs:
        job_id = local.install(pack)["job_id"]
        end = time.time() + 10
        while job_id and cm.get_job(job_id)["status"] == "running" and time.time() < end:
            time.sleep(0.02)
        assert not job_id or cm.get_job(job_id)["status"] == "done", cm.get_job(job_id)
        assert _done(srv, pack).state == "ready"


def test_first_download_sets_up_a_local_hardened_container(docker, srv):
    _setup(srv, "go")
    c = docker._find(local.NAME)
    host = c["body"]["HostConfig"]
    assert list(host["PortBindings"].values())[0][0]["HostIp"] == "127.0.0.1" and host["CapDrop"] == ["ALL"] and host["ReadonlyRootfs"]
    assert len(docker.generated.split("=", 1)[1]) >= 20
    assert local.autostart.enabled(local.NAME)
    s = local.status()
    assert s["ready"] and next(p for p in s["packs"] if p["id"] == "go")["entries"] == 2
    assert "secret-token" not in json.dumps(s) and "files" not in s["packs"][0]
    containers = len(docker.containers)
    _setup(srv, "chebi")
    assert len(docker.containers) == containers  # the second one reuses it
    assert local.installed().keys() == {"go", "chebi"}


def test_install_checks_the_disk_first(docker, srv):
    docker.usable = 1 * GB
    with pytest.raises(library_storage.NotEnoughSpace, match="AlphaFold DB: human.*on C:"):
        local.install("afdb_human")
    assert not docker._find(local.NAME) and not srv.JOBS
    with pytest.raises(ValueError, match="Unknown database"):
        local.install("../etc")


def test_stopped_service_says_so_and_starts_for_the_next_download(docker, srv):
    _setup(srv, "go")
    docker._find(local.NAME)["State"] = "exited"
    with pytest.raises(local.LocalUnavailable, match="stopped"):
        local.installed()
    assert local.installed_quiet() == {}
    _setup(srv, "chebi")
    assert docker._find(local.NAME)["State"] == "running"


ROUTES = [("GET", "/api/admin/local-databases"), ("DELETE", "/api/admin/local-databases"), ("POST", "/api/admin/local-databases/go"),
          ("DELETE", "/api/admin/local-databases/go"), ("POST", "/api/admin/local-databases/go/cancel"),
          ("POST", "/api/admin/local-databases/service/stop"), ("PUT", "/api/admin/local-databases/structures/4HHB"),
          ("DELETE", "/api/admin/local-databases/structures/4HHB")]


@pytest.mark.parametrize("method,url", ROUTES)
def test_routes_are_admin_only(flask_app, docker, srv, method, url):  # noqa: F811
    for user in (None, 2):
        assert _client(flask_app, user).open(url, method=method, json={}).status_code in (302, 401, 403)
    assert not docker._find(local.NAME) and not srv.JOBS


def test_every_change_is_csrf_protected():
    src = open(os.path.join(ROOT, "phonos_app/routes/api_local_databases.py"), encoding="utf-8").read()
    for block in src.split("@app.route(")[1:]:
        head = block.split("\ndef ")[0]
        assert "@admin_required" in head and ("@csrf_protect" in head) == ('methods=["GET"]' not in head), head


def test_admin_flow_over_http(flask_app, docker, srv):  # noqa: F811
    c = _client(flask_app, 1)
    r = c.post("/api/admin/local-databases/go", json={})
    assert r.status_code == 202, r.get_json()
    end = time.time() + 10
    while "go" not in srv.JOBS and time.time() < end:
        time.sleep(0.02)
    _done(srv, "go")
    d = c.get("/api/admin/local-databases").get_json()
    assert d["ready"] and [o["template"] for o in d["others"]] == ["colabfold-db"]
    docker.usable = 1
    r = c.post("/api/admin/local-databases/afdb_human", json={})
    assert r.status_code == 507 and "Free some space" in r.get_json()["message"]
    assert c.delete("/api/admin/local-databases/go").status_code == 200 and local.installed() == {}
    assert c.delete("/api/admin/local-databases").status_code == 200
    assert not docker._find(local.NAME) and library_templates.LOCALDB_VOLUME not in docker.volumes
