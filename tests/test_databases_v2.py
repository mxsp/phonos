"""Public databases v2: connectors, routes, Copilot database tools and parallel tool calls.

No test talks to a real database service: connectors get a fake HTTP session, routes and
Copilot tools a fake manager.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time

import pytest

os.environ.setdefault("ENABLE_COPILOT", "true")

from phonos_app.helpers import public_databases as pdbs  # noqa: E402
from phonos_app.helpers.public_databases import (  # noqa: E402
    DatabaseUnavailable,
    PublicDatabaseManager,
    detect_identifiers,
    is_formula,
)


class FakeResponse:
    def __init__(self, status=200, payload=None, text=None, headers=None):
        self.status_code = status
        self._payload = payload
        self.headers = headers or {}
        body = text if text is not None else json.dumps(payload if payload is not None else {})
        self.text = body
        self.content = body.encode()

    def json(self):
        return self._payload if self._payload is not None else json.loads(self.text)


def answer(connector, handler):
    """Route the connector's HTTP calls to ``handler(method, url, kwargs) -> FakeResponse``."""
    calls = []

    def request(method, url, timeout=None, **kwargs):
        calls.append((method, url, kwargs))
        return handler(method, url, kwargs)

    connector.session.request = request
    return calls


@pytest.fixture(autouse=True)
def _no_retry_wait(monkeypatch):
    monkeypatch.setattr(pdbs, "_retry_pause", lambda s: None)


# ---------------------------------------------------------------------------
# identifiers
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("query, expected", [
    ("4HHB", [("pdb", "4HHB")]),
    ("p69905", [("uniprot", "P69905"), ("alphafold", "P69905")]),
    ("HBA_HUMAN", [("uniprot", "HBA_HUMAN"), ("alphafold", "HBA_HUMAN")]),
    ("AF-P69905-F1", [("alphafold", "AF-P69905-F1"), ("uniprot", "P69905")]),
    ("2244", [("pubchem", "2244")]),
    ("CID 2244", [("pubchem", "2244")]),
    ("C9H8O4", [("pubchem", "C9H8O4")]),
    ("BRCA1", []),
    ("hemoglobin", []),
])
def test_detect_identifiers(query, expected):
    assert [(s["database"], s["id"]) for s in detect_identifiers(query)] == expected


def test_is_formula_needs_real_elements():
    assert is_formula("C9H8O4") and is_formula("H2O")
    assert not is_formula("BRCA1") and not is_formula("4HHB") and not is_formula("insulin")


def test_uniprot_query_builder():
    build = pdbs.UniProtConnector.build_query
    assert build("p69905") == "(accession:P69905)"
    assert build("HBA_HUMAN") == "(id:HBA_HUMAN)"
    assert build("BRCA1", {"reviewed": True, "organism": 9606}) == "(BRCA1) AND (reviewed:true) AND (organism_id:9606)"
    assert pdbs.UniProtConnector().clean_filters({"reviewed": "true", "organism": "human"}) == {
        "reviewed": True, "organism": 9606}


# ---------------------------------------------------------------------------
# connectors
# ---------------------------------------------------------------------------
_ENTRY_4HHB = {
    "rcsb_id": "4HHB",
    "struct": {"title": "THE CRYSTAL STRUCTURE OF HUMAN DEOXYHAEMOGLOBIN"},
    "struct_keywords": {"pdbx_keywords": "OXYGEN TRANSPORT"},
    "exptl": [{"method": "X-RAY DIFFRACTION"}],
    "rcsb_entry_info": {"resolution_combined": [1.74], "deposited_atom_count": 4779, "polymer_entity_count": 2,
                        "molecular_weight": 64.74},
    "rcsb_accession_info": {"deposit_date": "1984-03-07T00:00:00Z", "initial_release_date": "1984-07-17T00:00:00Z"},
    "polymer_entities": [
        {"rcsb_entity_source_organism": [{"ncbi_scientific_name": "Homo sapiens"}],
         "rcsb_polymer_entity": {"pdbx_description": "Hemoglobin subunit alpha"},
         "rcsb_polymer_entity_container_identifiers": {"uniprot_ids": ["P69905"]}},
        {"rcsb_entity_source_organism": [{"ncbi_scientific_name": "Homo sapiens"}],
         "rcsb_polymer_entity": {"pdbx_description": "Hemoglobin subunit beta"},
         "rcsb_polymer_entity_container_identifiers": {"uniprot_ids": ["P68871"]}},
    ],
    "nonpolymer_entities": [{"nonpolymer_comp": {"chem_comp": {"id": "HEM"}}},
                            {"nonpolymer_comp": {"chem_comp": {"id": "PO4"}}}],
}


def test_pdb_search_pages_and_reads_metadata():
    connector = pdbs.PDBConnector()

    def handler(method, url, kwargs):
        if url == connector.search_url:
            return FakeResponse(payload={"total_count": 9229,
                                         "result_set": [{"identifier": "4HHB"}, {"identifier": "9XYZ"}]})
        assert url == connector.graphql_url
        return FakeResponse(payload={"data": {"entries": [_ENTRY_4HHB]}})

    calls = answer(connector, handler)
    page = connector.search_page("hemoglobin", limit=2, offset=20)
    assert calls[0][2]["json"]["request_options"]["paginate"] == {"start": 20, "rows": 2}
    assert page["total"] == 9229 and [r["id"] for r in page["results"]] == ["4HHB", "9XYZ"]
    row = page["results"][0]
    assert row["organism"] == "Homo sapiens" and row["resolution"] == 1.74 and row["method"] == "X-RAY DIFFRACTION"
    assert row["ligands"] == ["HEM"] and row["uniprot_ids"] == ["P69905", "P68871"]
    assert row["release_date"] == "1984-07-17"
    # An entry the metadata query did not return keeps every key (None), not a crash.
    assert page["results"][1]["title"] == "9XYZ" and page["results"][1]["organism"] is None


def test_pdb_no_hits_and_missing_entry():
    connector = pdbs.PDBConnector()
    answer(connector, lambda m, u, k: FakeResponse(status=204, text="") if u == connector.search_url
           else FakeResponse(payload={"data": {"entries": []}}))
    assert connector.search_page("zzqxq") == {"results": [], "total": 0}
    with pytest.raises(LookupError):
        connector.get_metadata("0000")


def test_upstream_failure_is_reported_not_hidden():
    connector = pdbs.PDBConnector()
    calls = answer(connector, lambda m, u, k: FakeResponse(status=503, text="busy"))
    with pytest.raises(DatabaseUnavailable):
        connector.search_page("hemoglobin")
    assert len(calls) == 3  # retried twice
    assert connector.search("hemoglobin") == []  # legacy callers still get a list


def test_client_errors_are_not_retried():
    connector = pdbs.UniProtConnector()
    calls = answer(connector, lambda m, u, k: FakeResponse(status=404))
    with pytest.raises(LookupError):
        connector.fetch_file("P00000", "fasta")
    assert len(calls) == 1


def test_pubchem_falls_back_to_similar_names():
    connector = pdbs.PubChemConnector()

    def handler(method, url, kwargs):
        if "/compound/name/caffei/" in url:
            return FakeResponse(status=404, payload={"Fault": {}})
        if "/autocomplete/" in url:
            return FakeResponse(payload={"dictionary_terms": {"compound": ["Caffeine", "Caffeic acid"]}})
        if "/compound/name/Caffeine/" in url:
            return FakeResponse(payload={"IdentifierList": {"CID": [2519]}})
        if "/compound/name/Caffeic%20acid/" in url:
            return FakeResponse(payload={"IdentifierList": {"CID": [689043]}})
        assert "/compound/cid/2519,689043/property/" in url
        return FakeResponse(payload={"PropertyTable": {"Properties": [
            {"CID": 2519, "Title": "Caffeine", "MolecularFormula": "C8H10N4O2", "MolecularWeight": "194.19",
             "SMILES": "CN1C=NC2=C1C(=O)N(C(=O)N2C)C"},
            {"CID": 689043, "Title": "Caffeic Acid", "MolecularFormula": "C9H8O4", "MolecularWeight": "180.16"}]}})

    answer(connector, handler)
    page = connector.search_page("caffei", limit=10)
    assert [r["id"] for r in page["results"]] == ["2519", "689043"]
    assert page["matched"] == "similar names" and page["results"][0]["smiles"].startswith("CN1")
    assert page["results"][0]["molecular_weight"] == 194.19


def test_pubchem_has_no_pdb_format_and_serves_3d_sdf():
    connector = pdbs.PubChemConnector()
    calls = answer(connector, lambda m, u, k: FakeResponse(text="2244\n  3D\n$$$$\n"))
    content, name = connector.fetch_file("2244", "pdb")
    assert name == "CID_2244_3d.sdf" and calls[0][2]["params"] == {"record_type": "3d"}
    with pytest.raises(ValueError):
        connector.fetch_file("aspirin", "sdf")


def test_alphafold_gene_search_goes_through_uniprot_and_keeps_models():
    uniprot = pdbs.UniProtConnector()
    alphafold = pdbs.AlphaFoldConnector(uniprot)
    answer(uniprot, lambda m, u, k: FakeResponse(
        payload={"results": [{"primaryAccession": "P38398", "entryType": "UniProtKB reviewed (Swiss-Prot)"},
                             {"primaryAccession": "Q00000"}]}, headers={"x-total-results": "2"}))

    def af(method, url, kwargs):
        if url.endswith("/Q00000"):
            return FakeResponse(status=404)
        return FakeResponse(payload=[{"entryId": "AF-P38398-F1", "uniprotAccession": "P38398",
                                      "uniprotDescription": "BRCA1", "globalMetricValue": 41.3,
                                      "uniprotStart": 1, "uniprotEnd": 1863, "latestVersion": 6}])

    answer(alphafold, af)
    page = alphafold.search_page("BRCA1", limit=5, filters={"reviewed": True})
    assert page["via"] == "uniprot" and [r["id"] for r in page["results"]] == ["AF-P38398-F1"]
    assert page["results"][0]["plddt"] == 41.3 and page["results"][0]["sequence_length"] == 1863


def test_alphafold_metadata_never_invents_a_confidence():
    alphafold = pdbs.AlphaFoldConnector()
    answer(alphafold, lambda m, u, k: FakeResponse(payload=[{"entryId": "AF-P1-F1", "uniprotAccession": "P12345"}]))
    meta = alphafold.get_metadata("AF-P12345-F1")
    assert meta["plddt"] is None and meta["confidence"] is None


class CountingConnector(pdbs.DatabaseConnector):
    id = "pdb"
    default_format = "pdb"

    def __init__(self):
        super().__init__("PDB", "")
        self.calls = 0

    def search_page(self, query, limit=20, offset=0, filters=None):
        self.calls += 1
        return {"results": [{"id": f"{i}ABC"} for i in range(offset, offset + limit)], "total": 45}


def test_manager_pages_caches_suggests_and_validates():
    manager = PublicDatabaseManager()
    connector = CountingConnector()
    manager.databases["pdb"] = connector
    first = manager.search_page("pdb", "P69905", limit=20, offset=0)
    assert first["total"] == 45 and first["has_more"] is True
    assert [s["database"] for s in first["suggestions"]] == ["uniprot", "alphafold"]
    again = manager.search_page("pdb", "p69905 ", limit=20, offset=0)
    assert again["cached"] is True and connector.calls == 1
    last = manager.search_page("pdb", "P69905", limit=20, offset=40)
    assert last["has_more"] is False and len(last["results"]) == 20
    with pytest.raises(ValueError):
        manager.search_page("pdb", "x")
    with pytest.raises(ValueError):
        manager.search_page("genbank", "insulin")
    with pytest.raises(ValueError):
        manager.fetch_file("pdb", "../etc/passwd")


def test_legacy_db_manager_import_still_works():
    # helpers.databases.import_from_uniprot imports this name and calls fetch_entry.
    from phonos_app.helpers.public_databases import db_manager

    assert hasattr(db_manager.get_connector("uniprot"), "fetch_entry")


# ---------------------------------------------------------------------------
# routes
# ---------------------------------------------------------------------------
from production.database import init_db  # noqa: E402
from production.main import app  # noqa: E402
from phonos_app.helpers.database import get_db  # noqa: E402


class FakeManager:
    def __init__(self):
        self.fetched = []
        self.error = None

    def get_connector(self, database):
        return object() if database in ("pdb", "uniprot", "alphafold", "pubchem") else None

    def get_available_databases(self):
        return [{"id": "pdb", "name": "Protein Data Bank", "idFormat": "4HHB", "exampleQueries": ["x"],
                 "formats": [{"id": "pdb", "label": "PDB"}], "defaultFormat": "pdb", "filters": [],
                 "description": "Structures"}]

    def search_page(self, database, query, limit=20, offset=0, filters=None):
        if self.error:
            raise self.error
        results = [{"id": f"{i}CRN", "title": f"Crambin {i}", "organism": "Crambe"} for i in range(offset, offset + limit)]
        return {"database": database, "query": query, "results": results[:max(0, 45 - offset)], "total": 45,
                "has_more": offset + limit < 45, "filters": filters or {},
                "suggestions": [{"database": "uniprot", "id": "P69905", "kind": "UniProt accession",
                                 "label": "UniProt accession P69905"}]}

    def search(self, database, query, limit=20):
        return self.search_page(database, query, limit)["results"]

    def get_metadata(self, database, identifier):
        if identifier == "NOPE":
            raise LookupError("PDB entry NOPE was not found.")
        return {"id": identifier, "title": "Crambin"}

    def fetch_file(self, database, identifier, file_format=None):
        self.fetched.append(identifier)
        if identifier == "NOPE":
            raise LookupError("PDB entry NOPE was not found.")
        return b"HEADER    PLANT PROTEIN\nATOM      1  N   THR A   1\nEND\n", f"{identifier}.pdb"


@pytest.fixture()
def env(monkeypatch, tmp_path):
    monkeypatch.setitem(app.config, "ENABLE_COPILOT_ENV", True)
    monkeypatch.setenv("PHONOS_DATA_DIR", str(tmp_path / "data"))
    for var in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "PHONOS_AGENT_API_KEY", "AGENT_API_KEY",
                "PHONOS_AGENT_BASE_URL", "PHONOS_AGENT_MODEL"):
        monkeypatch.delenv(var, raising=False)
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    app.config.update(TESTING=True, DATABASE_FILE=path, DATABASE_URL="sqlite:///" + path)
    from phonos_app.agent import db as agent_db
    from phonos_app.agent import runner

    agent_db._READY.clear()
    runner._TEXT_MODE.clear()
    with app.app_context():
        init_db()
        db = get_db()
        db.execute("INSERT INTO users (user_id, username, plan, credits, is_admin, storage_quota, storage_used) "
                   "VALUES (%s, %s, %s, %s, %s, %s, %s)", ("dbadmin", "dbadmin", "free", 100, 1, 10_000_000, 0))
        db.commit()
        uid = db.execute("SELECT id FROM users WHERE username = 'dbadmin'").fetchone()["id"]
        db.execute("INSERT INTO projects (name, description, creator_id, project_type) VALUES (%s, %s, %s, %s)",
                   ("Crambin study", "", uid, "private"))
        db.commit()
        pid = db.execute("SELECT id FROM projects WHERE name = 'Crambin study'").fetchone()["id"]
    # After init_db, which sets its own default: project files go to this test's folder.
    monkeypatch.setitem(app.config, "JOB_OUTPUT_DIR_FALLBACK", str(tmp_path / "outputs"))
    client = app.test_client()
    with client.session_transaction() as session:
        session["user_id"] = uid
        session["username"] = "dbadmin"
        session["is_admin"] = True
    import sys

    import phonos_app.routes.api_databases as api_databases

    fake = FakeManager()
    # The Copilot tools import the package module; the app loads routes/api_databases.py from disk
    # as its own module (phonos_app/app.py:_load_direct_module), so patch both.
    monkeypatch.setattr(api_databases, "get_db_manager", lambda: fake)
    loaded = getattr(sys.modules.get("phonos_app.app"), "_database_routes_module", None)
    if loaded is not None and loaded is not api_databases:
        monkeypatch.setattr(loaded, "get_db_manager", lambda: fake)
    yield client, fake, pid
    try:
        os.unlink(path)
    except OSError:
        pass


def test_search_route_reports_real_pagination_and_hints(env):
    client, fake, _ = env
    data = client.get("/api/databases/pdb/search?query=crambin&limit=20&page=1&reviewed=true").get_json()
    assert data["pagination"] == {"page": 1, "limit": 20, "total": 45, "total_pages": 3, "has_next": True,
                                  "has_prev": False}
    assert data["suggestions"][0]["database"] == "uniprot" and len(data["results"]) == 20
    data = client.get("/api/databases/pdb/search?query=crambin&limit=20&page=3").get_json()
    assert data["pagination"]["has_next"] is False and data["count"] == 5


def test_search_route_error_statuses(env):
    client, fake, _ = env
    fake.error = DatabaseUnavailable("PDB did not answer (Timeout). Try again in a moment.")
    response = client.get("/api/databases/pdb/search?query=crambin")
    assert response.status_code == 502 and response.get_json()["retryable"] is True
    fake.error = ValueError("Enter at least 2 characters.")
    assert client.get("/api/databases/pdb/search?query=c").status_code == 400
    assert client.get("/api/databases/pdb/search?query=crambin&page=x").status_code == 400


def test_preview_and_download_routes(env):
    client, _, _ = env
    assert client.get("/api/databases/pdb/preview/NOPE").status_code == 404
    assert client.get("/api/databases/pdb/preview/1CRN").get_json()["metadata"]["title"] == "Crambin"
    response = client.get("/api/databases/pdb/1CRN/download")
    assert response.status_code == 200 and response.mimetype == "chemical/x-pdb"
    assert 'filename="1CRN.pdb"' in response.headers["Content-Disposition"]
    content = client.get("/api/databases/pdb/content/1CRN?format=pdb").get_json()
    assert content["format"] == "pdb" and content["content"].startswith("HEADER")


def test_batch_import_route(env):
    client, fake, pid = env
    response = client.post("/api/databases/pdb/import",
                           json={"project_id": pid, "identifiers": ["1CRN", "NOPE", "1CRN", "2CRN"]})
    data = response.get_json()
    assert response.status_code == 201 and data["status"] == "partial"
    assert [item["identifier"] for item in data["imported"]] == ["1CRN", "2CRN"]
    assert data["failed"] == [{"identifier": "NOPE", "message": "PDB entry NOPE was not found.", "status": 404}]
    assert fake.fetched == ["1CRN", "NOPE", "2CRN"]  # duplicates dropped
    with app.app_context():
        rows = get_db().execute("SELECT name, notes FROM files WHERE project_id = %s", (pid,)).fetchall()
    assert sorted(r["name"] for r in rows) == ["1CRN.pdb", "2CRN.pdb"]
    # single import keeps the old response shape
    single = client.post("/api/databases/pdb/import", json={"project_id": pid, "identifier": "3CRN"})
    assert single.status_code == 201 and single.get_json()["file"]["filename"] == "3CRN.pdb"
    missing = client.post("/api/databases/pdb/import", json={"project_id": pid, "identifier": "NOPE"})
    assert missing.status_code == 404
    too_many = client.post("/api/databases/pdb/import", json={"project_id": pid, "identifiers": [str(i) for i in range(21)]})
    assert too_many.status_code == 400


# ---------------------------------------------------------------------------
# Copilot: page context, database tools, parallel tool calls
# ---------------------------------------------------------------------------
def test_page_context_accepts_database_view_selection():
    from phonos_app.agent import page_context

    clean = page_context.sanitize({
        "route": "databases", "title": "Public Databases",
        "entity": {"type": "db_entry", "id": "pdb:4HHB", "label": "Deoxyhaemoglobin"},
        "selection": [{"type": "db_entry", "id": "pdb:2PGH"}, {"type": "db_entry", "id": "pdb:6IHX"}],
        "settings": {"database": "pdb", "query": "hemoglobin", "filter_reviewed": True},
        "facts": ["PDB search: 9229 hits, 20 shown", "pdb:2PGH Aquomet porcine hemoglobin (Sus scrofa)"],
    })
    text = page_context.render(clean)
    assert "db_entry #pdb:4HHB" in text and "pdb:2PGH" in text and "9229 hits" in text


def _run_tool(name, arguments, *, scope=None):
    from phonos_app.agent.tools import ToolContext, execute_tool

    with app.app_context():
        ctx = ToolContext(db=get_db(), user_id=1, is_admin=True, extras={"scope": scope})
        return execute_tool(ctx, name, arguments)


def test_database_search_tool_pages_and_hints(env):
    _, _, _ = env
    result = _run_tool("database_search", {"database": "PDB", "query": "crambin", "limit": 5, "offset": 40})
    assert result["total"] == 45 and len(result["results"]) == 5 and "next_offset" not in result
    assert result["also_try"][0].startswith("database_search(database='uniprot'")
    first = _run_tool("database_search", {"database": "pdb", "query": "crambin", "limit": 5})
    assert first["next_offset"] == 5 and "database_import" in first["hint"]


def test_database_import_tool_takes_several_ids(env, tmp_path):
    from phonos_app.agent import project_scope

    _, fake, pid = env
    with app.app_context():
        user = dict(get_db().execute("SELECT * FROM users WHERE username = 'dbadmin'").fetchone())
        scope = project_scope.resolve(get_db(), user, pid)
    result = _run_tool("database_import", {"database": "pdb", "identifiers": ["4CRN", "NOPE", "5CRN"]}, scope=scope)
    assert [i["identifier"] for i in result["imported"]] == ["4CRN", "5CRN"]
    assert result["failed"][0]["identifier"] == "NOPE" and "2 of 3" in result["summary"]
    with pytest.raises(Exception) as missing:
        _run_tool("database_import", {"database": "pdb", "identifiers": ["NOPE"]}, scope=scope)
    assert "Nothing was imported" in str(missing.value)


def test_plan_parallel_picks_independent_reads():
    from phonos_app.agent import runner

    def call(cid, name, args):
        return {"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}

    names = {"database_search", "pdb_search", "calculate", "chembl_activities"}
    calls = [call("a", "database_search", {"database": "pdb", "query": "x"}),
             call("b", "pdb_search", {"query": "insulin"}),
             call("c", "calculate", {"expression": "1+1"}),
             call("d", "database_search", {"database": "pdb", "query": "x"}),           # duplicate
             call("e", "chembl_activities", {"target": "CHEMBL203", "add_to_graph": True})]  # writes
    chosen = runner.plan_parallel(calls, available=names, known=names)
    assert sorted(chosen) == ["a", "b"]
    assert runner.plan_parallel(calls[:1] + calls[2:3], available=names, known=names) == {}


def _scripted_stream(monkeypatch, script):
    from phonos_app.agent import runner

    def fake_stream(**kwargs):
        item = script.pop(0)
        text, calls = item
        if text:
            yield {"type": "text", "text": text}
        yield {"type": "done", "usage": {}, "tool_calls": calls or [], "finish_reason": "stop"}

    monkeypatch.setattr(runner, "stream_completion", fake_stream)
    monkeypatch.setattr(runner, "pause", lambda s: None)


def _events(body: str) -> list[dict]:
    return [json.loads(line[5:]) for block in body.split("\n\n") for line in block.splitlines()
            if line.startswith("data:")]


def _turn(client, prompt):
    client.put("/api/agent/settings", json={"base_url": "http://127.0.0.1:11434/v1", "model": "local",
                                            "max_steps": 6, "tool_loading": "all", "web_enabled": True,
                                            "hindsight_review": "off", "helios_visualizer": "off"})
    chat_id = client.post("/api/agent/chats", json={}).get_json()["chat"]["id"]
    return _events(client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": prompt}).get_data(as_text=True))


def test_runner_runs_independent_lookups_in_parallel(env, monkeypatch):
    client, fake, _ = env
    threads, lock = set(), threading.Lock()
    original = fake.search_page

    def slow_search(database, query, **kwargs):
        with lock:
            threads.add(threading.current_thread().name)
        time.sleep(0.4)
        return original(database, query, **kwargs)

    fake.search_page = slow_search
    calls = [{"id": f"c{i}", "type": "function", "function": {
        "name": "database_search", "arguments": json.dumps({"database": db, "query": "crambin"})}}
        for i, db in enumerate(("pdb", "uniprot", "pubchem"))]
    _scripted_stream(monkeypatch, [("Searching three databases.", calls), ("Found crambin everywhere.", None)])
    started = time.monotonic()
    events = _turn(client, "search the databases for crambin")
    elapsed = time.monotonic() - started
    results = [e for e in events if e["type"] == "tool_result"]
    assert [r["ok"] for r in results] == [True, True, True]
    assert all(r["parallel"] for r in results) and all(e["parallel"] for e in events if e["type"] == "tool_call")
    assert [r["id"] for r in results] == ["c0", "c1", "c2"]  # results keep the call order
    assert len(threads) == 3 and elapsed < 1.1, (threads, elapsed)


def test_runner_reruns_a_parallel_tool_that_needs_the_database(env, monkeypatch):
    client, fake, _ = env
    from phonos_app.agent import tools

    def list_with_db(ctx, args):
        ctx.db.execute("SELECT 1").fetchone()  # not allowed in a worker thread
        return {"ok": True, "summary": "listed from the main thread"}

    monkeypatch.setattr(tools.TOOLS["database_list"], "handler", list_with_db)
    calls = [{"id": "x1", "type": "function", "function": {"name": "database_list", "arguments": "{}"}},
             {"id": "x2", "type": "function", "function": {
                 "name": "database_search", "arguments": json.dumps({"database": "pdb", "query": "crambin"})}}]
    _scripted_stream(monkeypatch, [("", calls), ("Done.", None)])
    events = _turn(client, "list the databases and search pdb")
    results = {e["id"]: e for e in events if e["type"] == "tool_result"}
    assert results["x1"]["ok"] and results["x1"]["parallel"] is False
    assert results["x1"]["summary"] == "listed from the main thread"
    assert results["x2"]["ok"] and results["x2"]["parallel"] is True
