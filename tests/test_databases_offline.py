"""Databases view, Online / Offline: offline answers come from this server only.

    .venv/bin/python -m pytest tests/test_databases_offline.py -q
"""
import json
import os
import socket
import sys

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from tests.test_container_manager import _client, flask_app  # noqa: E402,F401
from tests.test_local_databases import _setup, docker, source, srv  # noqa: E402,F401
from phonos_app.helpers import local_connectors as lc  # noqa: E402
from phonos_app.helpers import local_databases as local  # noqa: E402
from phonos_app.helpers import public_databases as pd  # noqa: E402


@pytest.fixture()
def no_internet(monkeypatch):
    """Any connection that is not to this machine fails the test."""
    tried = []
    real = socket.socket.connect

    def connect(self, address):
        if isinstance(address, tuple) and address[0] not in ("127.0.0.1", "::1", "localhost"):
            tried.append(address)
            raise OSError("no internet in this test")
        return real(self, address)

    def lookup(host, *args, **kwargs):
        if host not in ("127.0.0.1", "localhost", "::1", None, ""):
            tried.append(host)
            raise socket.gaierror("no internet in this test")
        return real_lookup(host, *args, **kwargs)

    real_lookup = socket.getaddrinfo
    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    return tried


def test_offline_lists_and_searches_only_what_is_installed(flask_app, docker, srv, no_internet):  # noqa: F811
    c = _client(flask_app, 2)  # an ordinary user
    empty = c.get("/api/databases/available?source=offline").get_json()
    assert empty["source"] == "offline" and empty["databases"] == [] and "Model Library" in empty["message"]
    _setup(srv, "uniprot_sprot", "pdb_index", "go")
    d = c.get("/api/databases/available?source=offline").get_json()
    assert [x["id"] for x in d["databases"]] == ["uniprot", "pdb", "go"] and all(x["local"] for x in d["databases"])
    assert next(x for x in d["databases"] if x["id"] == "pdb")["defaultFormat"] == "fasta"
    packs = next(x for x in d["databases"] if x["id"] == "uniprot")["packs"]
    assert [p["id"] for p in packs] == ["uniprot_sprot"] and packs[0]["entries"] > 0 and packs[0]["name"]

    # An empty offline search lists what is downloaded, page by page.
    r = c.get("/api/databases/uniprot/search?query=&limit=1&source=offline").get_json()
    assert r["pagination"]["total"] == packs[0]["entries"] and len(r["results"]) == 1

    r = c.get("/api/databases/uniprot/search?query=hemoglobin&source=offline").get_json()
    assert (r["source"], r["pagination"]["total"], r["results"][0]["reviewed"]) == ("offline", 2, True)
    r = c.get("/api/databases/uniprot/search?query=hemoglobin&organism=10090&source=offline").get_json()
    assert [x["id"] for x in r["results"]] == ["P01942"]
    meta = c.get("/api/databases/uniprot/preview/P69905?source=offline").get_json()["metadata"]
    assert meta["gene_name"] == "HBA1" and meta["sequence"].startswith("MVLSPADKTN") and meta["local"]
    assert c.get("/api/databases/uniprot/P69905/download?source=offline").data.startswith(b">sp|P69905|")
    # Not installed, unknown or misspelt: refused, not looked up online.
    for url in ("/api/databases/pubchem/search?query=aspirin&source=offline", "/api/databases/alphafold/search?query=BRCA1&source=offline",
                "/api/databases/uniprot/search?query=hemoglobin&source=ofline", "/api/databases/ncbi_protein/preview/NP_000537?source=offline"):
        assert c.get(url).status_code == 400, url
    assert c.get("/api/databases/uniprot/preview/Q99999?source=offline").status_code == 404
    r = c.get("/api/databases/pdb/content/4HHB?format=pdb&source=offline")
    assert r.status_code == 404 and "Keep offline" in r.get_json()["message"]
    assert no_internet == []


def test_offline_never_falls_back_when_the_container_is_down(flask_app, docker, srv, no_internet):  # noqa: F811
    _setup(srv, "uniprot_sprot")
    docker._find(local.NAME)["State"] = "exited"
    c = _client(flask_app, 2)
    r = c.get("/api/databases/uniprot/search?query=hemoglobin&source=offline")
    assert r.status_code == 502 and "stopped" in r.get_json()["message"]
    d = c.get("/api/databases/available?source=offline").get_json()
    assert d["databases"] == [] and "stopped" in d["message"]
    assert no_internet == []


def test_local_connectors_cannot_open_a_connection():
    connector = lc.LocalConnector("uniprot")
    assert not hasattr(connector, "session") and connector.base_url == ""
    with pytest.raises(pd.DatabaseUnavailable):
        connector._request("GET", "https://rest.uniprot.org/")
    with pytest.raises(pd.DatabaseUnavailable):
        connector._safe_request("https://rest.uniprot.org/")


def test_online_lists_everything_and_marks_local_copies(flask_app, docker, srv):  # noqa: F811
    c = _client(flask_app, 2)
    before = c.get("/api/databases/available").get_json()
    assert isinstance(before, list) and not any(d.get("local") for d in before)
    ids = [d["id"] for d in before]
    assert {"pdb", "uniprot", "alphafold", "pubchem"} <= set(ids) and "go" not in ids
    _setup(srv, "uniprot_sprot", "go")
    after = {d["id"]: d for d in c.get("/api/databases/available").get_json()}
    assert after["uniprot"]["local"] and not after["pdb"]["local"] and after["go"]["localOnly"]
    assert len(after["uniprot"]["formats"]) > 2  # online keeps its own formats
    # A database that exists only as a local copy is answered locally in Online too.
    assert c.get("/api/databases/go/search?query=apoptotic").get_json()["results"][0]["id"] == "GO:0006915"


def test_online_and_offline_do_not_share_answers(docker, srv, monkeypatch):  # noqa: F811
    _setup(srv, "uniprot_sprot")
    online = pd.PublicDatabaseManager()
    monkeypatch.setattr(online.databases["uniprot"], "search_page", lambda *a, **k: {"results": [{"id": "ONLINE"}], "total": 1})
    monkeypatch.setattr(pd, "_shared_manager", online)
    assert lc.manager_for("online", "uniprot").search_page("uniprot", "hemoglobin")["results"][0]["id"] == "ONLINE"
    assert lc.manager_for("offline", "uniprot").search_page("uniprot", "hemoglobin")["results"][0]["id"] != "ONLINE"
    assert lc.manager_for("online", "uniprot").search_page("uniprot", "hemoglobin")["results"][0]["id"] == "ONLINE"


def test_results_are_fresh_after_an_install(docker, srv):  # noqa: F811
    _setup(srv, "afdb_ecoli")
    m = lc.offline_manager()
    assert m.search_page("alphafold", "hemoglobin")["total"] == 1
    _setup(srv, "chebi")
    assert m.search_page("chebi", "caffeine")["total"] == 1
    local.remove("afdb_ecoli")
    with pytest.raises(ValueError, match="not installed"):
        m.search_page("alphafold", "hemoglobin")


def test_paging_and_alphafold_ids(docker, srv):  # noqa: F811
    _setup(srv, "uniprot_sprot", "afdb_ecoli")
    m = lc.offline_manager()
    one, two = (m.search_page("uniprot", "hemoglobin", limit=1, offset=o) for o in (0, 1))
    assert one["has_more"] and not two["has_more"] and one["results"][0]["id"] != two["results"][0]["id"]
    for ident in ("P69905", "AF-P69905-F1", "AF-P69905-F1-model_v6"):
        assert m.fetch_file("alphafold", ident, "pdb")[0].startswith(b"HEADER"), ident
    with pytest.raises(ValueError, match="available as"):
        m.fetch_file("alphafold", "P69905", "xml")


def test_import_from_the_local_copy(flask_app, docker, srv, no_internet, tmp_path, monkeypatch):  # noqa: F811
    """The whole import: fetched from the container, scanned, written to the project folder, registered as a file."""
    _setup(srv, "go")
    monkeypatch.setitem(flask_app.config, "JOB_OUTPUT_DIR_FALLBACK", str(tmp_path))
    monkeypatch.setattr("phonos_app.helpers.projects.get_project_assignment", lambda *a: "Project Manager")
    from phonos_app.helpers.database import get_db

    with flask_app.app_context():
        db = get_db()
        db.execute("INSERT INTO projects (id, name) VALUES (77, 'Offline')")
        db.commit()
    c = _client(flask_app, 1)
    r = c.post("/api/databases/go/import", json={"project_id": 77, "identifier": "GO:0006915", "source": "offline"})
    assert r.status_code == 201, r.get_json()
    files = [os.path.join(d, f) for d, _, names in os.walk(tmp_path) for f in names if f.startswith("GO_")]
    assert len(files) == 1 and open(files[0], "rb").read().startswith(b"[Term]\nid: GO:0006915")
    with flask_app.app_context():
        row = get_db().execute("SELECT name, notes FROM files WHERE project_id = 77").fetchone()
    assert row["name"] == "GO_0006915.txt" and "(local copy)" in row["notes"]
    r = c.post("/api/databases/pubchem/import", json={"project_id": 77, "identifier": "2244", "source": "offline"})
    assert r.status_code == 400 and no_internet == []


def test_keep_offline_is_for_admins_and_stores_the_structure(flask_app, docker, srv, monkeypatch):  # noqa: F811
    _setup(srv, "pdb_index")
    from phonos_app.routes import api_databases

    class Online:
        def fetch_file(self, database, identifier, kind):
            if kind == "cif":
                raise LookupError("no cif")
            return b"ATOM kept", "4HHB.pdb"

    monkeypatch.setattr(api_databases, "get_db_manager", lambda: Online())
    assert _client(flask_app, 2).put("/api/admin/local-databases/structures/4HHB", json={}).status_code in (302, 403)
    r = _client(flask_app, 1).put("/api/admin/local-databases/structures/4hhb", json={})
    assert r.status_code == 200 and r.get_json()["formats"] == ["pdb"], r.get_json()
    user = _client(flask_app, 2)
    assert user.get("/api/databases/pdb/content/4HHB?format=pdb&source=offline").get_json()["content"] == "ATOM kept"
    assert user.get("/api/databases/pdb/search?query=4HHB&source=offline").get_json()["results"][0]["offline_formats"] == ["fasta", "pdb"]


def test_copilot_tools_can_search_offline(docker, srv, no_internet):  # noqa: F811
    from phonos_app.agent import cowork_tools as ct

    ctx = type("Ctx", (), {"extras": {}, "db": None, "user_id": 1})()
    assert ct.database_list(ctx, {"source": "offline"})["databases"] == []
    _setup(srv, "chebi")
    out = ct.database_search(ctx, {"database": "chebi", "query": "caffeine", "source": "offline"})
    assert out["total"] == 1 and out["results"][0]["id"] == "CHEBI:27732"
    assert [d["id"] for d in ct.database_list(ctx, {"source": "offline"})["databases"]] == ["chebi"]
    for args in ({"database": "pubchem", "query": "aspirin", "source": "offline"}, {"database": "chebi", "query": "x1", "source": "somewhere"}):
        with pytest.raises(ct.ToolError):
            ct.database_search(ctx, args)
    assert no_internet == []


def test_view_confirms_offline_and_sends_the_source_everywhere():
    js = open(os.path.join(ROOT, "static/js/databases.js"), encoding="utf-8").read()
    assert "this.state.source = 'online'" in js
    assert "!d.localOnly" in js
    for piece in ("'&limit=20&page=' + currentPage + this._src('&')", "encodeURIComponent(fmt) + this._src('&')",
                  "encodeURIComponent(entryId) + this._src('?')", "requested + this._src('&')"):
        assert piece in js, piece
    assert js.count("source: this.state.source\n") == 2  # single and bulk import


# --------------------------------------------------------------------------- Model Library subtabs
def test_model_library_has_four_subtabs(flask_app):  # noqa: F811
    html = _client(flask_app, 1).get("/admin/fragment/models").get_data(as_text=True)
    import re

    assert re.findall(r'data-lib-tab="(\w+)"', html) == ["overview", "biotech", "ollama", "cloud"]
    panes = re.findall(r'<div class="lib-pane" id="lib-pane-(\w+)"[^>]*?( hidden)?>', html)
    assert panes == [("overview", ""), ("biotech", " hidden"), ("ollama", " hidden"), ("cloud", " hidden"), ("database", " hidden")]
    at = {name: html.index(f'id="lib-pane-{name}"') for name in ("overview", "biotech", "ollama", "cloud", "database")}
    assert at["overview"] < html.index('id="ml-found"') < html.index('id="ml-hf-card"') < at["biotech"] < html.index('id="ml-grid"') < at["ollama"] < at["cloud"] < html.index('id="ml-ffc-card"') < at["database"]
    assert html.index('id="ml-downloads"') < at["overview"]  # visible in every subtab
    assets = json.loads(re.search(r"data-assets='([^']*)'", html).group(1).replace("&#34;", '"').replace("&quot;", '"'))
    for f in ("admin_library_tabs.js", "admin_ollama.js", "admin_databases.js", "admin_cloud.js", "admin_library.css"):
        assert f in assets and os.path.exists(os.path.join(ROOT, "static", f.rsplit(".", 1)[1], f))


def test_new_scripts_follow_the_hub_rules():
    import re

    page = open(os.path.join(ROOT, "templates/admin_accounts.html"), encoding="utf-8").read()
    views = open(os.path.join(ROOT, "static/js/server_views.js"), encoding="utf-8").read()
    for f in ("admin_library_tabs.js", "admin_ollama.js", "admin_databases.js"):
        src = open(os.path.join(ROOT, "static/js", f), encoding="utf-8").read()
        assert not re.search(r"(?<![\w.])(confirm|prompt|alert)\(", src), f  # native dialogs are suppressed in embedded views
        assert f"'{f}'" in views and f"js/{f}" in page, f


def test_german_texts_cover_the_new_tabs():
    import re

    de = json.load(open(os.path.join(ROOT, "static/locales/de.json"), encoding="utf-8"))

    def has(key):
        node = de
        for part in key.split("."):
            node = node.get(part) if isinstance(node, dict) else None
        return isinstance(node, str) and bool(node)

    missing = set()
    for f in ("admin_library_tabs.js", "admin_ollama.js", "admin_databases.js"):
        src = open(os.path.join(ROOT, "static/js", f), encoding="utf-8").read()
        missing |= {k for k in re.findall(r"T\('([\w.]+)'\s*,", src) if not has(k)}
    for p in local.catalog()["packs"]:
        missing |= {k for k in (f"hub.databases.about.{p['id']}", f"hub.databases.offline.{p['id']}") if not has(k)}
    assert not missing, sorted(missing)
