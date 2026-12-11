"""Scientific database keys: storage, where a key may travel, request spacing, and the tools and
connectors that use them.  No test talks to a real service."""
from __future__ import annotations

import json
import os
import tempfile
import urllib.parse

import pytest

os.environ.setdefault("ENABLE_COPILOT", "true")

from production.database import init_db  # noqa: E402
from production.main import app  # noqa: E402
from phonos_app.agent import biodb_tools, concurrency, literature, scholar_tools, tool_tree, websearch  # noqa: E402
from phonos_app.agent.tools import TOOLS, ToolError, pack_of, packs_for_turn  # noqa: E402
from phonos_app.helpers import public_databases as pdbs, service_keys as sk  # noqa: E402
from phonos_app.helpers.database import get_db  # noqa: E402

SECRET = "abcdef0123456789abcdef0123456789beef"
EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for service in sk.SERVICES.values():
        for name in service.env:
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(sk, "_STATE", {"keys": {}, "at": 0.0})
    monkeypatch.setattr(sk, "_SLOTS", {})
    monkeypatch.setattr(concurrency, "_eventlet_mode", lambda: False)
    monkeypatch.setattr(websearch, "resolve_public", lambda host, port: "93.184.216.34")
    monkeypatch.setattr(websearch, "_uses_proxy", lambda scheme: False)


@pytest.fixture()
def waits(monkeypatch):
    """Recorded instead of slept; the clock moves with them."""
    clock, out = {"t": 1000.0}, []

    def pause(seconds):
        out.append(round(seconds, 2))
        clock["t"] += seconds

    monkeypatch.setattr(concurrency, "pause", pause)
    monkeypatch.setattr(sk.time, "monotonic", lambda: clock["t"])
    return out


def wire(monkeypatch, answer):
    """Answer requests on the wire with ``answer(url, headers)`` → (status, headers, body); returns what was sent."""
    sent = []

    def get(url, headers):
        sent.append((url, headers))
        return answer(url, headers)

    monkeypatch.setattr(websearch, "_pinned_get", get)
    return sent


def ok(payload):
    return lambda url, headers: (200, {"content-type": "application/json"}, json.dumps(payload).encode())


# ---------------------------------------------------------------------------
# where a key may travel
# ---------------------------------------------------------------------------
def test_each_service_gets_its_key_its_own_way(monkeypatch):
    for service in sk.SERVICES.values():
        monkeypatch.setenv(service.env[0], SECRET)
    url, headers = sk.authorize(f"{EUTILS}/esearch.fcgi?db=gene", {})
    assert url == f"{EUTILS}/esearch.fcgi?db=gene&tool=phonos&api_key={SECRET}" and headers == {}
    assert sk.authorize("https://api.semanticscholar.org/graph/v1/x", {"A": "b"}) == (
        "https://api.semanticscholar.org/graph/v1/x", {"A": "b", "x-api-key": SECRET})
    assert sk.authorize("https://api.core.ac.uk/v3/x", {})[1] == {"Authorization": "Bearer " + SECRET}
    assert sk.authorize("https://api.omim.org/api/entry", {})[1] == {"ApiKey": SECRET}
    assert sk.authorize("https://api.crossref.org/works", {})[0].endswith("?mailto=" + SECRET)
    assert sk.authorize("https://api.unpaywall.org/v2/10.1/x", {})[0].endswith("?email=" + SECRET)


@pytest.mark.parametrize("url", [
    "http://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi", "https://eutils.ncbi.nlm.nih.gov.evil.example/x",
    "https://evil.example/?u=eutils.ncbi.nlm.nih.gov", "https://www.ncbi.nlm.nih.gov/gene/7157",
    "https://api.openalex.org@evil.example/works",
])
def test_a_key_never_goes_to_another_host_or_over_plain_http(monkeypatch, url):
    monkeypatch.setenv("NCBI_API_KEY", SECRET)
    monkeypatch.setenv("OPENALEX_API_KEY", SECRET)
    assert sk.authorize(url, {}) == (url, {})


def test_database_lookups_are_keyed_but_a_url_the_model_chose_is_not(monkeypatch, waits):
    monkeypatch.setenv("NCBI_API_KEY", SECRET)
    sent = wire(monkeypatch, ok({"a": "1"}))
    websearch._open(f"{EUTILS}/einfo.fcgi", accept="application/json")
    assert SECRET in sent[0][0]
    page = websearch.fetch(f"{EUTILS}/einfo.fcgi")
    assert SECRET not in sent[1][0] and "final_url" not in page


def test_redirects_lose_the_key(monkeypatch, waits):
    monkeypatch.setenv("NCBI_API_KEY", SECRET)

    def answer(url, headers):
        if "eutils" in url:
            return 302, {"location": "https://mirror.example/x?api_key=" + SECRET + "&db=gene"}, b""
        return 200, {"content-type": "text/plain"}, b"ok"

    sent = wire(monkeypatch, answer)
    _body, _ctype, final = websearch._open_bytes(f"{EUTILS}/x", accept="*/*", keyed=True)
    assert sent[1][0] == final == "https://mirror.example/x?db=gene"


def test_errors_name_the_key_problem_without_the_key(monkeypatch, waits):
    sent = wire(monkeypatch, lambda url, headers: (400, {}, b'{"error":"API key invalid","api-key":"' + SECRET.encode() + b'"}'))
    monkeypatch.setenv("NCBI_API_KEY", SECRET)
    with pytest.raises(websearch.WebError) as info:
        websearch._open(f"{EUTILS}/x")
    assert "refused the configured key" in str(info.value) and SECRET not in str(info.value) and len(sent) == 1

    def broken(url, headers):
        raise OSError("bad url " + url)

    monkeypatch.setattr(websearch, "_pinned_get", broken)
    with pytest.raises(websearch.WebError) as info:
        websearch._open(f"{EUTILS}/x")
    assert SECRET not in str(info.value) and "[key]" in str(info.value) and info.value.__cause__ is None


def test_rate_limit_without_a_key_says_how_to_raise_it(monkeypatch, waits):
    wire(monkeypatch, lambda url, headers: (429, {}, b""))
    with pytest.raises(websearch.WebError) as info:
        websearch._open("https://api.semanticscholar.org/graph/v1/paper/search?query=x")
    assert "HTTP 429" in str(info.value) and "semanticscholar.org/product/api" in str(info.value)


# ---------------------------------------------------------------------------
# spacing and retries
# ---------------------------------------------------------------------------
def test_requests_are_spaced_to_the_limit_and_a_key_raises_it(monkeypatch, waits):
    for _ in range(7):
        sk.throttle(f"{EUTILS}/x", concurrency.pause)
    assert waits == [1.05, 1.05]            # 3 at once, then a second later, …
    waits.clear()
    monkeypatch.setenv("NCBI_API_KEY", SECRET)
    sk._SLOTS.clear()
    for _ in range(10):
        sk.throttle(f"{EUTILS}/x", concurrency.pause)
    assert waits == []
    sk.throttle("https://example.org/", concurrency.pause)
    assert waits == []


def test_a_full_queue_is_refused_instead_of_waiting_for_minutes(waits):
    for _ in range(10):
        sk.throttle("https://gnomad.broadinstitute.org/api", concurrency.pause)
    with pytest.raises(sk.RateLimited):
        sk.throttle("https://gnomad.broadinstitute.org/api", concurrency.pause)


def test_busy_services_are_retried_with_their_own_delay(monkeypatch, waits):
    answers = [(429, {"retry-after": "2"}, b""), (503, {}, b""), (200, {"content-type": "text/plain"}, b"fine")]
    wire(monkeypatch, lambda url, headers: answers.pop(0))
    assert websearch._open("https://reactome.org/x")[0] == "fine"
    assert waits == [2.0, 3.0]
    wire(monkeypatch, lambda url, headers: (429, {"retry-after": "3600"}, b""))
    with pytest.raises(websearch.WebError):
        websearch._open("https://reactome.org/x")
    assert waits == [2.0, 3.0]              # an hour is not waited for


# ---------------------------------------------------------------------------
# settings routes
# ---------------------------------------------------------------------------
@pytest.fixture()
def client(monkeypatch, tmp_path):
    monkeypatch.setitem(app.config, "ENABLE_COPILOT_ENV", True)
    monkeypatch.setenv("PHONOS_DATA_DIR", str(tmp_path / "data"))
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    app.config.update(TESTING=True, DATABASE_FILE=path, DATABASE_URL="sqlite:///" + path)
    from phonos_app.agent import db as agent_db

    agent_db._READY.clear()
    with app.app_context():
        init_db()
        db = get_db()
        for name, admin in (("kadmin", 1), ("kuser", 0)):
            db.execute("INSERT INTO users (user_id, username, plan, credits, is_admin, storage_quota, storage_used) "
                       "VALUES (%s, %s, %s, %s, %s, %s, %s)", (name, name, "free", 100, admin, 10_000_000, 0))
        db.commit()
        ids = {row["username"]: row["id"] for row in db.execute("SELECT id, username FROM users").fetchall()}
    test_client = app.test_client()

    def login(name):
        with test_client.session_transaction() as sess:
            sess.clear()
            sess["user_id"], sess["username"], sess["is_admin"] = ids[name], name, name == "kadmin"

    monkeypatch.setenv("ENCRYPTION_KEY", "test-encryption-key-for-service-keys")
    login("kadmin")
    yield test_client, login
    try:
        os.unlink(path)
    except OSError:
        pass


def test_keys_are_sealed_hidden_and_removable(client):
    http, login = client
    rows = {r["id"]: r for r in http.get("/api/agent/db-keys").get_json()["services"]}
    assert set(rows) == set(sk.SERVICES) and not any(r["set"] for r in rows.values())
    assert rows["biogrid"]["required"] and not rows["ncbi"]["required"]

    answer = http.put("/api/agent/db-keys/ncbi", json={"key": f"  {SECRET} "})
    assert answer.status_code == 200 and SECRET not in answer.get_data(as_text=True)
    row = next(r for r in answer.get_json()["services"] if r["id"] == "ncbi")
    assert row["stored"] and row["stored_hint"] == "…beef" and sk.key("ncbi") == SECRET
    with app.app_context():
        sealed = get_db().execute("SELECT setting_value FROM phonos_agent_settings WHERE setting_key = %s", ("dbkey:ncbi",)).fetchone()
    assert SECRET not in sealed["setting_value"] and sealed["setting_value"].startswith(("pv1:", "pd1:"))
    for path in ("/api/agent/config", "/api/agent/settings", "/api/agent/db-keys"):
        assert SECRET not in http.get(path).get_data(as_text=True)

    http.put("/api/agent/db-keys/ncbi", json={"key": "replacement-key-1234"})
    assert sk.key("ncbi") == "replacement-key-1234"
    assert http.delete("/api/agent/db-keys/ncbi").status_code == 200 and sk.key("ncbi") == ""


def test_a_key_is_not_stored_when_it_cannot_be_encrypted(client, monkeypatch):
    http, _login = client
    monkeypatch.delenv("ENCRYPTION_KEY", raising=False)
    monkeypatch.delenv("PHONOS_DATA_KEYS", raising=False)
    answer = http.put("/api/agent/db-keys/ncbi", json={"key": SECRET})
    assert answer.status_code == 400 and "plain text" in answer.get_json()["message"]
    with app.app_context():
        assert not get_db().execute("SELECT 1 FROM phonos_agent_settings WHERE setting_key = %s", ("dbkey:ncbi",)).fetchone()


@pytest.mark.parametrize("service, value", [("ncbi", ""), ("ncbi", "two words"), ("ncbi", "x\r\nHost: evil"), ("ncbi", "schlüssel"),
                                            ("contact", "not-an-address"), ("nope", "abc")])
def test_bad_keys_are_refused(client, service, value):
    http, _login = client
    assert http.put(f"/api/agent/db-keys/{service}", json={"key": value}).status_code == 400


def test_only_administrators_manage_keys(client):
    http, login = client
    login("kuser")
    assert http.get("/api/agent/db-keys").status_code == 403
    assert http.put("/api/agent/db-keys/ncbi", json={"key": SECRET}).status_code == 403
    assert http.delete("/api/agent/db-keys/ncbi").status_code == 403
    assert http.post("/api/agent/db-keys/ncbi/test", json={"key": SECRET}).status_code == 403


def test_test_button_checks_a_typed_key_without_storing_it(client, monkeypatch, waits):
    http, _login = client
    sent = wire(monkeypatch, lambda url, headers: (200, {"x-ratelimit-limit": "10"}, b"{}"))
    data = http.post("/api/agent/db-keys/ncbi/test", json={"key": SECRET}).get_json()
    assert data["ok"] and data["limit"] == "10" and SECRET in sent[0][0] and sk.key("ncbi") == ""
    wire(monkeypatch, lambda url, headers: (400, {}, b'{"error":"API key invalid"}'))
    answer = http.post("/api/agent/db-keys/ncbi/test", json={"key": SECRET})
    assert answer.status_code == 400 and "does not accept this key" in answer.get_data(as_text=True)
    assert http.post("/api/agent/db-keys/omim/test", json={}).status_code == 400   # nothing stored, nothing typed


# ---------------------------------------------------------------------------
# tools
# ---------------------------------------------------------------------------
def serve(monkeypatch, responses, posts=None):
    calls = []

    def open_(url, *, accept=""):
        calls.append(url)
        for needle, value in responses.items():
            if needle in url:
                if isinstance(value, Exception):
                    raise value
                return (value if isinstance(value, str) else json.dumps(value)), "application/json"
        raise websearch.WebError("The server answered with HTTP 404.")

    monkeypatch.setattr(websearch, "_open", open_)
    monkeypatch.setattr(websearch, "post_json", lambda url, payload: json.dumps(posts(payload)) if posts else "{}")
    return calls


def test_every_tool_sits_on_a_known_node_and_the_prompts_name_real_tools():
    names = {spec.name for spec in biodb_tools.BIODB_SPECS}
    assert all(tool_tree.known(pack_of(TOOLS[n])) and TOOLS[n].network and not TOOLS[n].mutates for n in names)
    # model_runs.py tells the model to delegate to these; they used to be missing.
    assert {"clinvar_search", "opentargets_search", "reactome_lookup", "ncbi_gene", "kegg_lookup"} <= names


@pytest.mark.parametrize("prompt, node", [
    ("Is BRCA1 c.68_69del pathogenic?", "omics.variants"), ("annotate rs7903146", "omics.variants"),
    ("which pathways is TP53 in?", "omics.pathways"), ("find GEO datasets GSE12345", "omics.genes"),
    ("any clinical trials for imatinib?", "omics.drugs"),
])
def test_words_load_the_right_node(prompt, node):
    assert tool_tree.covers(packs_for_turn(prompt), node)


def test_clinvar_rows_and_query(monkeypatch):
    calls = serve(monkeypatch, {
        "esearch": {"esearchresult": {"count": "2", "idlist": ["1", "2"]}},
        "esummary": {"result": {"uids": ["1", "2"], "1": {
            "accession": "VCV1", "title": "c.743G>A", "obj_type": "single nucleotide variant", "genes": [{"symbol": "TP53"}],
            "variation_set": [{"variation_loc": [{"assembly_name": "GRCh38", "chr": "17", "start": "7674220", "stop": "7674220"}]}],
            "germline_classification": {"description": "Pathogenic", "review_status": "reviewed by expert panel",
                                        "trait_set": [{"trait_name": "not provided"}, {"trait_name": "Li-Fraumeni syndrome"}]}},
            "2": {"accession": "VCV2", "title": "x", "germline_classification": {"trait_set": [{"trait_name": "not provided"}]}}}}})
    out = biodb_tools.clinvar_search(None, {"gene": "TP53", "query": "NM_000546.6:c.743G>A", "significance": "pathogenic"})
    assert out["results"][0]["condition"] == "Li-Fraumeni syndrome" and out["results"][0]["grch38"] == "17:7674220-7674220"
    assert "condition" not in out["results"][1]          # "not provided" must not become a disease in the graph
    term = urllib.parse.parse_qs(urllib.parse.urlsplit(calls[0]).query)["term"][0]
    assert term == 'TP53[gene] AND "NM_000546.6:c.743G>A" AND "clinsig pathogenic"[Properties]'


def test_variant_on_the_minus_strand_is_looked_up_in_gnomad_on_the_plus_strand(monkeypatch):
    asked = []

    def posts(payload):
        asked.append(payload["variables"]["v"])
        return {"data": {"variant": {"joint": {"ac": 12, "an": 1000, "populations": [{"id": "afr", "ac": 1, "an": 10}, {"id": "afr_XX", "ac": 1, "an": 5}]}}}}

    serve(monkeypatch, {"vep/human/hgvs": [{
        "assembly_name": "GRCh38", "seq_region_name": "17", "start": 7674220, "end": 7674220, "strand": -1, "allele_string": "G/A",
        "most_severe_consequence": "missense_variant", "transcript_consequences": [
            {"gene_symbol": "TP53", "impact": "MODERATE", "transcript_id": "ENST_other", "variant_allele": "A"},
            {"gene_symbol": "TP53", "impact": "MODERATE", "mane_select": "NM_000546.6", "variant_allele": "A", "hgvsp": "P:p.Arg248Gln"}],
        "colocated_variants": [{"id": "rs11540652", "clin_sig": ["pathogenic"]}]}]}, posts)
    out = biodb_tools.variant_annotate(None, {"variant": "NM_000546.6:c.743G>A"})
    assert asked == ["17-7674220-C-T"] and out["gnomad"]["allele_frequency"] == 0.012
    assert out["gnomad"]["by_population"] == {"African": 0.1}
    assert len(out["consequences"]) == 1 and out["consequences"][0]["transcript"] == "NM_000546.6"


def test_bad_input_is_refused_before_any_request(monkeypatch):
    calls = serve(monkeypatch, {})
    for name, args in (("variant_annotate", {"variant": "TP53"}), ("ncbi_search", {"database": "nope", "query": "x"}),
                       ("ncbi_fetch", {"id": "../x"}), ("clinvar_search", {}), ("clinical_trials", {"nct_id": "NCT1"}),
                       ("go_annotations", {"protein": "a/b"}), ("reactome_lookup", {}), ("gene_constraint", {"gene": 'x"}'}),
                       ("opentargets_search", {}), ("drug_label", {"drug": "x", "sections": ["nope"]})):
        with pytest.raises(ToolError) as info:
            TOOLS[name].handler(None, args)
        assert info.value.kind == "invalid_args", name
    assert calls == []


def test_long_records_need_a_range(monkeypatch):
    calls = serve(monkeypatch, {"esummary": {"result": {"uids": ["1"], "1": {"slen": 83257441, "title": "chromosome 17"}}},
                                "efetch": ">NC_000017.11:1-4 x\nACGT\n"})
    with pytest.raises(ToolError, match="Pass start and end"):
        biodb_tools.ncbi_fetch(None, {"id": "NC_000017.11"})
    out = biodb_tools.ncbi_fetch(None, {"id": "NC_000017.11", "start": 1, "end": 900000})
    assert out["sequence"] == "ACGT" and "seq_stop=60000" in calls[-1] and "db=nuccore" in calls[-1]


def test_services_that_need_a_key_say_so_and_use_it(monkeypatch):
    calls = serve(monkeypatch, {"thebiogrid": {
        "1": {"OFFICIAL_SYMBOL_A": "TP53", "OFFICIAL_SYMBOL_B": "MDM2", "EXPERIMENTAL_SYSTEM": "Two-hybrid", "PUBMED_ID": 1,
              "EXPERIMENTAL_SYSTEM_TYPE": "physical", "THROUGHPUT": "Low Throughput"},
        "2": {"OFFICIAL_SYMBOL_A": "MDM2", "OFFICIAL_SYMBOL_B": "TP53", "EXPERIMENTAL_SYSTEM": "Co-crystal Structure", "PUBMED_ID": 2,
              "EXPERIMENTAL_SYSTEM_TYPE": "physical", "THROUGHPUT": "Low Throughput"},
        "3": {"OFFICIAL_SYMBOL_A": "TP53", "OFFICIAL_SYMBOL_B": "EP300", "EXPERIMENTAL_SYSTEM": "Negative Genetic", "PUBMED_ID": 3,
              "EXPERIMENTAL_SYSTEM_TYPE": "genetic", "THROUGHPUT": "High Throughput"}}})
    for name, args in (("biogrid_interactions", {"genes": ["TP53"]}), ("omim_search", {"query": "BRCA1"})):
        with pytest.raises(ToolError, match="Scientific databases") as info:
            TOOLS[name].handler(None, args)
        assert info.value.kind == "unavailable"
    assert calls == []
    monkeypatch.setenv("BIOGRID_API_KEY", SECRET)
    out = biodb_tools.biogrid_interactions(None, {"genes": "TP53", "evidence": "physical"})
    assert out["interactions"] == [{"a": "MDM2", "b": "TP53", "publications": 2, "systems": ["Co-crystal Structure", "Two-hybrid"],
                                    "pmids": ["1", "2"], "low_throughput": True}]
    assert SECRET not in json.dumps(out) and SECRET not in calls[0]


def test_core_source_and_unpaywall_fallback(monkeypatch):
    calls = serve(monkeypatch, {
        "api.core.ac.uk": {"results": [{"id": 7, "title": "A thesis", "documentType": "thesis", "yearPublished": 2023,
                                        "authors": [{"name": "Doe, J"}], "downloadUrl": "https://core.ac.uk/download/7.pdf"}]},
        "api.unpaywall.org": {"best_oa_location": {"url_for_pdf": None}, "oa_locations": [{"url_for_pdf": "https://repo.example/a.pdf"}]}})
    found = scholar_tools.search_records("protein design", ["core"], scholar_tools._filters({"year_from": 2022, "types": ["dissertation"]}))
    assert found["records"][0]["type"] == "dissertation" and found["records"][0]["open_access"] and not found["errors"]
    assert "yearPublished" in calls[0]
    monkeypatch.setattr(literature, "pdf_sections", lambda url: [("Page 1", "x" * 2000)] if "repo.example" in url else [])
    record = {"doi": "10.1/x", "ids": {}}
    assert literature.full_text(record)[0] == [] and len(calls) == 1    # no address: Unpaywall is not asked
    monkeypatch.setenv("PHONOS_CONTACT_EMAIL", "lab@example.org")
    assert literature.full_text(record)[1] == "unpaywall-pdf"


# ---------------------------------------------------------------------------
# Databases view connectors
# ---------------------------------------------------------------------------
class Response:
    def __init__(self, payload, status=200):
        self.status_code, self._payload = status, payload
        self.text = payload if isinstance(payload, str) else json.dumps(payload)
        self.content = self.text.encode()

    def json(self):
        return json.loads(self.text)


def connect(connector, handler):
    calls = []

    def request(method, url, timeout=None, params=None, headers=None):
        calls.append((url, params or {}))
        return handler(url, params or {})

    connector.session.request = request
    return calls


def test_ncbi_connector_searches_and_fetches_with_the_key(monkeypatch, waits):
    monkeypatch.setenv("NCBI_API_KEY", SECRET)
    manager = pdbs.PublicDatabaseManager()

    def handler(url, params):
        if "esearch" in url:
            return Response({"esearchresult": {"count": "1", "idlist": ["9"]}})
        if "esummary" in url:
            return Response({"result": {"uids": ["9"], "9": {"accessionversion": "NP_000537.3", "title": "p53", "slen": 393,
                                                             "organism": "Homo sapiens", "updatedate": "2026/01/02"}}})
        return Response(">NP_000537.3 p53\nMEEP\nQSDP\n" if params["rettype"] == "fasta" else "LOCUS  NP_000537\n")

    calls = connect(manager.get_connector("ncbi_protein"), handler)
    page = manager.search_page("ncbi_protein", "p53", filters={"organism": "human"})
    assert page["results"][0]["id"] == "NP_000537.3" and page["total"] == 1 and SECRET not in json.dumps(page)
    assert calls[0][1]["term"] == "(p53) AND txid9606[Organism:exp]" and all("api_key=" + SECRET in url for url, _ in calls)
    assert manager.get_metadata("ncbi_protein", "NP_000537.3")["sequence"] == "MEEPQSDP"
    assert manager.fetch_file("ncbi_protein", "NP_000537.3")[1] == "NP_000537.3.fasta"
    assert manager.fetch_file("ncbi_protein", "NP_000537.3", "gb") == (b"LOCUS  NP_000537\n", "NP_000537.3.gb")


def test_ncbi_connector_refuses_chromosomes(waits):
    connector = pdbs.PublicDatabaseManager().get_connector("ncbi_nucleotide")
    calls = connect(connector, lambda url, params: Response({"result": {"uids": ["1"], "1": {"accessionversion": "NC_000017.11", "slen": 83257441}}}))
    with pytest.raises(ValueError, match="cannot be imported"):
        connector.fetch_file("NC_000017.11")
    assert len(calls) == 1


def test_chembl_connector(waits):
    connector = pdbs.PublicDatabaseManager().get_connector("chembl")
    molecule = {"molecule_chembl_id": "CHEMBL941", "pref_name": "IMATINIB", "max_phase": "4.0", "molecule_type": "Small molecule",
                "molecule_properties": {"full_mwt": "493.62"}, "molecule_structures": {"canonical_smiles": "CCO", "molfile": "\n  RDKit\n\nM  END\n"}}
    connect(connector, lambda url, params: Response(molecule) if url.endswith("CHEMBL941.json") else Response({}, 404))
    assert connector.search_page("chembl941")["results"][0]["max_phase"] == 4.0
    content, name = connector.fetch_file("CHEMBL941", "sdf")
    assert name == "CHEMBL941.sdf" and content.endswith(b"$$$$\n") and b"M  END\n> <chembl_id>\nCHEMBL941" in content
    assert connector.fetch_file("CHEMBL941", "smiles") == (b"CCO\tCHEMBL941\n", "CHEMBL941.smi")
    with pytest.raises(LookupError):
        connector.fetch_file("CHEMBL1")


def test_identifiers_point_to_the_new_databases():
    found = lambda text: [(s["database"], s["id"]) for s in pdbs.detect_identifiers(text)]  # noqa: E731
    assert found("np_000537.3") == [("ncbi_protein", "NP_000537.3")] and found("NM_000546.6") == [("ncbi_nucleotide", "NM_000546.6")]
    assert found("chembl941") == [("chembl", "CHEMBL941")] and found("BRCA1") == [] and found("hemoglobin") == []
