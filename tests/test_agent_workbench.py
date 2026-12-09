"""Copilot workbench: interface levels, schema migrations, the artifact side frame,
the paper library, the research journal / evidence log and history summaries."""
from __future__ import annotations

import json
import os
import tempfile

import pytest

os.environ.setdefault("ENABLE_COPILOT", "true")

from production.database import init_db  # noqa: E402
from production.main import app  # noqa: E402
from phonos_app.helpers.database import get_db  # noqa: E402
from phonos_app.agent import artifacts, ui_prefs  # noqa: E402


# ---------------------------------------------------------------------------
# pure helpers
# ---------------------------------------------------------------------------
def test_ui_prefs_normalize_and_effective():
    assert ui_prefs.normalize(None) == {"level": "simple", "overrides": {}}
    prefs = ui_prefs.normalize({"level": "expert", "overrides": {"tool_detail": "chips", "thinking": 0,
                                                                "nope": True, "routines": None},
                                "frame_width": 99999, "sidebar": False})
    assert prefs == {"level": "expert", "overrides": {"tool_detail": "chips", "thinking": False}, "sidebar": False}
    eff = ui_prefs.effective(prefs)
    assert eff["tool_detail"] == "chips" and eff["thinking"] is False and eff["turn_stats"] is True
    simple = ui_prefs.effective({"level": "simple"})
    assert simple["tool_detail"] == "summary" and simple["routines"] is False and simple["auto_open_artifacts"] is True
    assert ui_prefs.normalize({"level": "galaxy"})["level"] == "simple"
    assert ui_prefs.normalize({"overrides": {"tool_detail": "everything"}})["overrides"] == {}


@pytest.mark.parametrize("kind,content,display,action,expected", [
    ("svg", "<svg/>", None, "created", "panel"),
    ("pdb", "ATOM", "auto", "created", "panel"),
    ("markdown", "short", None, "created", "inline"),
    ("markdown", "x" * 2000, None, "created", "panel"),
    ("csv", "a,b\n1,2", "panel", "created", "panel"),
    ("svg", "<svg/>", "inline", "created", "inline"),
    ("svg", "<svg/>", None, "updated", "inline"),
    ("svg", "<svg/>", "panel", "updated", "panel"),
])
def test_artifact_display_resolution(kind, content, display, action, expected):
    assert artifacts.resolve_display(kind, content, display, action=action) == expected


# ---------------------------------------------------------------------------
# app fixture
# ---------------------------------------------------------------------------
@pytest.fixture()
def env(monkeypatch, tmp_path):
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
        for name, admin in (("wadmin", 1), ("wsci", 0), ("wother", 0)):
            db.execute(
                "INSERT INTO users (user_id, username, plan, credits, is_admin, storage_quota, storage_used) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (name, name, "free", 100, admin, 10_000_000, 0),
            )
        db.commit()
        ids = {row["username"]: row["id"] for row in db.execute("SELECT id, username FROM users").fetchall()}
        db.execute("INSERT INTO projects (name, description, creator_id) VALUES (%s, %s, %s)",
                   ("Trp-cage", "demo", ids["wadmin"]))
        db.commit()
        pid = db.execute("SELECT id FROM projects WHERE name = %s", ("Trp-cage",)).fetchone()["id"]
    client = app.test_client()

    def login(name: str):
        with client.session_transaction() as session:
            session.clear()
            session["user_id"] = ids[name]
            session["username"] = name
            session["is_admin"] = name == "wadmin"

    login("wadmin")
    yield client, ids, login, pid
    try:
        os.unlink(path)
    except OSError:
        pass


def _tool(client, name, arguments=None, project_id=None):
    body = {"arguments": arguments or {}, "context": {}}
    if project_id is not None:
        body["project_id"] = project_id
    response = client.post(f"/api/agent/tools/{name}/run", json=body)
    return response.status_code, response.get_json()


def test_migrations_are_recorded_once(env):
    from phonos_app.agent import db as agent_db

    with app.app_context():
        db = get_db()
        agent_db.ensure_schema(db)
        assert agent_db.schema_version(db) == agent_db.SCHEMA_VERSION
        rows = db.execute("SELECT version FROM phonos_agent_schema_version ORDER BY version").fetchall()
        assert [r["version"] for r in rows] == list(range(1, agent_db.SCHEMA_VERSION + 1))
        # Running again applies nothing.
        assert agent_db.apply_migrations(db) == []
        for table in ("phonos_agent_user_prefs", "phonos_agent_papers", "phonos_agent_paper_chunks",
                      "phonos_agent_journal", "phonos_agent_evidence", "phonos_agent_graph_aliases",
                      "phonos_agent_runs"):
            db.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()
        assert agent_db._has_column(db, "phonos_agent_graph_edges", "confidence")
        assert agent_db._has_column(db, "phonos_agent_chat_prefs", "summary")


def test_ui_prefs_api_is_per_user(env):
    client, ids, login, pid = env
    data = client.get("/api/agent/ui").get_json()
    assert data["prefs"]["level"] == "simple" and data["effective"]["tool_detail"] == "summary"
    assert set(data["levels"]) == {"simple", "standard", "expert"} and "thinking" in data["options"]
    saved = client.put("/api/agent/ui", json={"level": "expert", "overrides": {"turn_stats": False}}).get_json()
    assert saved["prefs"]["level"] == "expert" and saved["effective"]["turn_stats"] is False
    assert saved["effective"]["tool_detail"] == "table"
    # Changing only the level resets single switches; frame width is kept.
    client.put("/api/agent/ui", json={"frame_width": 640})
    again = client.put("/api/agent/ui", json={"level": "standard"}).get_json()
    assert again["prefs"]["overrides"] == {} and again["prefs"]["frame_width"] == 640
    assert client.put("/api/agent/ui", json={"level": "wizard"}).status_code == 422
    login("wsci")
    assert client.get("/api/agent/ui").get_json()["prefs"]["level"] == "simple"


def test_ui_prefs_rail_sections_opt_in_and_out(env):
    client, ids, login, pid = env
    assert "rail" not in client.get("/api/agent/ui").get_json()["prefs"]
    # Each section is saved on its own; the other keeps its choice.
    client.put("/api/agent/ui", json={"rail": {"tools": True}})
    saved = client.put("/api/agent/ui", json={"rail": {"plan": False}}).get_json()
    assert saved["prefs"]["rail"] == {"plan": False, "tools": True}
    # A level change keeps the sidebar; null puts one section back to its default.
    client.put("/api/agent/ui", json={"level": "expert"})
    again = client.put("/api/agent/ui", json={"rail": {"plan": None}}).get_json()
    assert again["prefs"]["rail"] == {"tools": True} and again["prefs"]["level"] == "expert"
    assert client.put("/api/agent/ui", json={"rail": "plan"}).status_code == 422
    # Unknown sections and non-boolean values are dropped.
    assert ui_prefs.normalize({"rail": {"plan": "yes", "tools": False, "graph": True}})["rail"] == {"tools": False}
    assert "rail" not in ui_prefs.normalize({"rail": {"plan": 1}})


def test_artifact_display_and_show_artifact(env):
    client, ids, login, pid = env
    status, data = _tool(client, "create_artifact", {"kind": "svg", "title": "Fig", "content": "<svg xmlns='http://www.w3.org/2000/svg'/>"})
    assert status == 200 and data["result"]["ok"]
    uid = data["result"]["artifact"]["uid"]
    status, data = _tool(client, "show_artifact", {"uid": uid})
    assert status == 200 and data["result"]["ok"] and "side frame" in data["result"]["summary"]
    assert "_artifact_event" not in data["result"]
    status, data = _tool(client, "show_artifact", {"uid": "art_missing"})
    assert data["result"]["ok"] is False or status >= 400
    # Another user cannot show it.
    login("wsci")
    status, data = _tool(client, "show_artifact", {"uid": uid})
    assert data["result"]["ok"] is False or status >= 400


def test_artifact_events_carry_display():
    item = {"uid": "art_x", "version": 1, "kind": "pdb", "title": "Model", "content": "ATOM"}
    assert artifacts.event_payload(item, action="created")["display"] == "panel"
    assert artifacts.event_payload(item, action="created", display="inline")["display"] == "inline"
    assert artifacts.show_payload(item) == {"type": "show_artifact", "uid": "art_x", "version": 1,
                                            "kind": "pdb", "title": "Model"}


def test_depict_smiles(env):
    client, ids, login, pid = env
    response = client.get("/api/agent/depict?smiles=c1ccccc1O")
    assert response.status_code == 200 and response.mimetype == "image/svg+xml"
    assert b"<svg" in response.data and b"<script" not in response.data
    assert client.get("/api/agent/depict?smiles=not_a_smiles(").status_code == 422
    assert client.get("/api/agent/depict").status_code == 400


# ---------------------------------------------------------------------------
# literature sources (network stubbed)
# ---------------------------------------------------------------------------
ARXIV_ATOM = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">
  <entry>
    <id>http://arxiv.org/abs/2401.01234v2</id>
    <published>2024-01-03T00:00:00Z</published>
    <title>Folding  the Trp-cage
      with diffusion</title>
    <summary>We fold the Trp-cage miniprotein with a diffusion model.</summary>
    <author><name>Ada Lovelace</name></author><author><name>Alan Turing</name></author>
    <arxiv:doi>10.1000/TRP.2024</arxiv:doi>
    <link title="pdf" href="http://arxiv.org/pdf/2401.01234v2" type="application/pdf"/>
    <arxiv:primary_category term="q-bio.BM"/>
    <category term="q-bio.BM"/>
  </entry>
</feed>"""

OPENALEX_WORKS = {"results": [{
    "id": "https://openalex.org/W42", "doi": "https://doi.org/10.1000/trp.2024", "title": "Folding the Trp-cage with diffusion",
    "publication_year": 2024, "cited_by_count": 7, "authorships": [{"author": {"display_name": "Ada Lovelace"}}],
    "abstract_inverted_index": {"We": [0], "fold": [1], "it.": [2]}, "open_access": {"is_oa": True},
    "primary_location": {"source": {"display_name": "J. Folding"}, "landing_page_url": "https://example.org/p"},
    "ids": {"openalex": "https://openalex.org/W42"}, "referenced_works": ["https://openalex.org/W1"],
}, {
    "id": "https://openalex.org/W43", "doi": None, "title": "Another paper", "publication_year": 2020,
    "authorships": [], "primary_location": {}, "ids": {},
}]}

JATS = """<article><front><article-meta><abstract><p>Short abstract.</p></abstract></article-meta></front>
<body><sec><title>Introduction</title><p>Trp-cage is a twenty residue miniprotein.</p></sec>
<sec><title>Methods</title><sec><title>Simulation</title><p>We ran molecular dynamics for one microsecond.</p></sec>
<fig><caption><p>RMSD over time.</p></caption></fig></sec></body></article>"""


def test_parse_ids():
    from phonos_app.agent import literature as lit

    assert lit.parse_id("arxiv:2401.01234v2") == ("arxiv", "2401.01234v2")
    assert lit.parse_id("2401.01234") == ("arxiv", "2401.01234")
    assert lit.parse_id("https://doi.org/10.1000/ABC.1") == ("doi", "10.1000/ABC.1")
    assert lit.parse_id("10.1101/2024.01.01.123456") == ("doi", "10.1101/2024.01.01.123456")
    assert lit.parse_id("PMC123456") == ("pmcid", "PMC123456")
    assert lit.parse_id("pmid:3456789") == ("pmid", "3456789")
    assert lit.parse_id("W2741809807") == ("openalex", "W2741809807")
    assert lit.parse_id("PPR12345") == ("ppr", "PPR12345")
    with pytest.raises(lit.LiteratureError):
        lit.parse_id("hello world")


def test_source_parsers():
    from phonos_app.agent import literature as lit

    (paper,) = lit._arxiv_entries(ARXIV_ATOM)
    assert paper["id"] == "arxiv:2401.01234" and paper["title"] == "Folding the Trp-cage with diffusion"
    assert paper["doi"] == "10.1000/trp.2024" and paper["authors"] == ["Ada Lovelace", "Alan Turing"]
    assert paper["pdf_url"].startswith("https://") and paper["year"] == 2024 and paper["ids"]["arxiv"] == "2401.01234"
    assert lit.paper_key(paper) == "doi:10.1000/trp.2024"
    work = lit._openalex_record(OPENALEX_WORKS["results"][0])
    assert work["abstract"] == "We fold it." and work["ids"]["openalex"] == "W42" and work["doi"] == "10.1000/trp.2024"
    sections = lit._jats_sections(JATS)
    assert sections[0] == ("Abstract", "Short abstract.")
    assert ("Methods › Simulation", "We ran molecular dynamics for one microsecond.") in sections
    assert any(text.startswith("[Figure/Table] RMSD") for _s, text in sections)
    parser = lit._ArxivHtml()
    parser.feed("<html><body><h2>1 Introduction</h2><p>" + "Proteins fold quickly. " * 4 + "</p>"
                "<math>x</math><section class='ltx_bibliography'><p>Ref one which is long enough to count.</p></section>"
                "</body></html>")
    assert parser.out and parser.out[0][0] == "1 Introduction" and not any("Ref one" in t for _s, t in parser.out)


def test_search_merges_sources(monkeypatch):
    from phonos_app.agent import literature as lit

    def fake_get(url, accept="application/json"):
        if "export.arxiv.org" in url:
            return ARXIV_ATOM
        if "openalex" in url:
            return json.dumps(OPENALEX_WORKS)
        raise lit.LiteratureError("offline")

    monkeypatch.setattr(lit, "_get", fake_get)
    data = lit.search("trp-cage folding", sources=["arxiv", "openalex", "europepmc"], limit=10)
    assert data["errors"].get("europepmc") == "offline"
    keys = [lit.paper_key(r) for r in data["results"]]
    assert keys.count("doi:10.1000/trp.2024") == 1 and len(data["results"]) == 2
    merged = data["results"][0]
    assert merged["ids"]["arxiv"] == "2401.01234" and merged["ids"]["openalex"] == "W42" and merged["cited_by"] == 7


def test_chunking_and_bibtex():
    from phonos_app.agent import library

    chunks = library.chunk_sections([("Intro", "Sentence about proteins. " * 200), ("Page 3", "Tiny"),
                                     ("Methods", "We used GROMACS with the CHARMM36 force field for all runs.")])
    assert all(len(c["text"]) <= library.CHUNK_CHARS * 1.6 for c in chunks)
    assert [c["seq"] for c in chunks] == list(range(1, len(chunks) + 1))
    assert chunks[-1]["section"] == "Methods" and not any(c["text"] == "Tiny" for c in chunks)
    bib = library.bibtex({"title": "Folding the Trp-cage", "authors": ["Ada Lovelace"], "year": 2024,
                          "venue": "", "doi": "", "url": "https://arxiv.org/abs/2401.01234",
                          "meta": {"ids": {"arxiv": "2401.01234"}}})
    assert bib.startswith("@misc{lovelace2024folding,") and "eprint = {2401.01234}" in bib


def _stub_literature(monkeypatch):
    from phonos_app.agent import literature as lit

    paper = lit._arxiv_entries(ARXIV_ATOM)[0]
    other = lit._openalex_record(OPENALEX_WORKS["results"][1])

    def fake_get(identifier):
        kind, value = lit.parse_id(identifier)
        if kind == "arxiv":
            return dict(paper)
        if kind == "openalex" and value == "W43":
            return dict(other)
        raise lit.LiteratureError("not found")

    def fake_full_text(record):
        if record["ids"].get("arxiv"):
            return lit._jats_sections(JATS) + [("Results", "The diffusion model reached 1.2 angstrom RMSD to the "
                                                "NMR structure of Trp-cage after refinement. " * 3)], "arxiv-html"
        return [], "no open-access full text is known for this paper"

    monkeypatch.setattr(lit, "get", fake_get)
    monkeypatch.setattr(lit, "full_text", fake_full_text)


def _web_on(client):
    assert client.put("/api/agent/settings", json={"base_url": "http://127.0.0.1:11434/v1", "model": "local",
                                                   "web_enabled": True, "max_steps": 10}).status_code == 200


def test_library_tools_roundtrip(env, monkeypatch):
    client, ids, login, pid = env
    _stub_literature(monkeypatch)
    _web_on(client)
    status, data = _tool(client, "library_add", {"ids": ["arxiv:2401.01234", "openalex:W43", "pmid:1"],
                                                 "tags": ["Folding"]}, pid)
    assert status == 200, data
    result = data["result"]
    assert result["ok"] and len(result["added"]) == 2 and result["failed"][0]["id"] == "pmid:1"
    first = result["added"][0]
    assert first["full_text"] and first["passages"] >= 3 and first["cite"].startswith("P")
    assert result["added"][1]["full_text"] is False and "no_full_text" in result["added"][1]
    # Adding again updates in place.
    status, data = _tool(client, "library_add", {"ids": ["arxiv:2401.01234"]}, pid)
    assert len(data["result"]["added"]) == 1
    status, data = _tool(client, "library_list", {}, pid)
    assert "2 of 2" in data["result"]["summary"] and data["result"]["papers"][-1]["tags"] == ["folding"]

    status, data = _tool(client, "library_search", {"query": "RMSD of the diffusion model to NMR"}, pid)
    passages = data["result"]["passages"]
    assert passages and passages[0]["cite"].startswith(first["cite"] + ":") and "RMSD" in passages[0]["text"]
    status, data = _tool(client, "library_read", {"paper": first["cite"], "section": "methods"}, pid)
    assert data["result"]["passages"][0]["section"].startswith("Methods")
    assert [o["section"] for o in data["result"]["outline"]][:2] == ["Introduction", "Methods › Simulation"]
    status, data = _tool(client, "library_cite", {"papers": [first["cite"] + ":2"]}, pid)
    assert "@article{lovelace2024folding" in data["result"]["text"]

    # The paper is a node in the project graph.
    graph = client.get(f"/api/agent/graph?project={pid}").get_json()
    assert any(n["key"] == "paper:doi:10.1000/trp.2024" for n in graph["nodes"])

    # Another user's personal library is separate; the project library needs project access.
    login("wother")
    status, data = _tool(client, "library_search", {"query": "RMSD"})
    assert data["result"]["passages"] == []
    status, data = _tool(client, "library_list", {}, pid)
    assert status == 403 or data["result"]["ok"] is False

    login("wadmin")
    status, data = _tool(client, "library_remove", {"paper": first["cite"]}, pid)
    assert data["result"]["ok"]
    status, data = _tool(client, "library_search", {"query": "RMSD diffusion"}, pid)
    assert not any(p["cite"].startswith(first["cite"] + ":") for p in data["result"]["passages"])


def test_library_routes(env, monkeypatch):
    client, ids, login, pid = env
    _stub_literature(monkeypatch)
    assert client.put("/api/agent/settings", json={"base_url": "http://127.0.0.1:11434/v1", "model": "local",
                                                   "web_enabled": False, "max_steps": 10}).status_code == 200
    assert client.post(f"/api/agent/library?project={pid}", json={"ids": ["arxiv:2401.01234"]}).status_code == 403
    _web_on(client)
    added = client.post(f"/api/agent/library?project={pid}", json={"ids": ["arxiv:2401.01234"]}).get_json()
    paper_id = added["added"][0]["id"]
    index = client.get(f"/api/agent/library?project={pid}").get_json()
    assert index["total"] == 1 and index["search_mode"] == "keyword" and index["web"] is True
    hits = client.get(f"/api/agent/library/search?project={pid}&q=molecular+dynamics").get_json()["passages"]
    assert hits and hits[0]["paper_id"] == paper_id
    detail = client.get(f"/api/agent/library/{paper_id}?project={pid}").get_json()
    assert detail["paper"]["title"].startswith("Folding") and detail["bibtex"].startswith("@article")
    patched = client.patch(f"/api/agent/library/{paper_id}?project={pid}", json={"tags": ["Key"], "notes": "n"})
    assert patched.get_json()["paper"]["tags"] == ["key"]
    bib = client.get(f"/api/agent/library/bibtex?project={pid}")
    assert bib.status_code == 200 and b"@article" in bib.data
    # The personal library does not see project papers.
    assert client.get("/api/agent/library").get_json()["total"] == 0
    login("wother")
    assert client.get(f"/api/agent/library?project={pid}").status_code in (400, 403)
    login("wadmin")
    assert client.delete(f"/api/agent/library/{paper_id}?project={pid}").status_code == 200
    assert client.get(f"/api/agent/library?project={pid}").get_json()["total"] == 0


def test_library_context_in_prompt(env, monkeypatch):
    client, ids, login, pid = env
    _stub_literature(monkeypatch)
    _web_on(client)
    _tool(client, "library_add", {"ids": ["arxiv:2401.01234"]})
    from phonos_app.agent import harness, runner

    with app.app_context():
        db = get_db()
        user = {"id": ids["wadmin"], "username": "wadmin"}
        block = runner.library_context(db, user, None, "What RMSD did the diffusion model reach?", {})
        assert "[P" in block and "RMSD" in block
        assert runner.library_context(db, user, None, "RMSD", {"library_context": "off"}) == ""
        assert runner.library_context(db, {"id": ids["wsci"]}, None, "RMSD", {}) == ""
        assert "paper library" in harness.library_block(block) and harness.library_block("") == ""


# ---------------------------------------------------------------------------
# system prompt and tool calling
# ---------------------------------------------------------------------------
def test_harness_covers_research_method_and_citations():
    from phonos_app.agent import harness

    text = harness.DEFAULT_HARNESS
    for phrase in ("## Research method", "## Evidence and citations", "[P12:3]", "show_artifact",
                   "library_add", "model prediction", "{max_steps}", "{permission}"):
        assert phrase in text
    rules = harness.rules_block(web_enabled=False, shell_ready=False, mode="ask")
    assert "library_search" in rules and "DISABLED" in rules


def test_harness_encourages_subagents():
    from phonos_app.agent import harness, subagents

    text = harness.DEFAULT_HARNESS
    for phrase in ("## Subagents", "delegate_parallel", "delegate_task", "independent strands", "self-contained",
                   "reviewer", "cannot see this chat"):
        assert phrase in text
    # The rule survives an administrator's custom harness and states the helpers' budget.
    rules = harness.rules_block(web_enabled=True, shell_ready=False, mode="ask")
    assert "delegate_parallel" in rules and f"up to {subagents.SUB_MAX_STEPS} read-only tool steps" in rules


def test_argument_repair():
    from phonos_app.agent import toolcalls

    schema = {"type": "object", "properties": {
        "query": {"type": "string"}, "smiles": {"type": "string"}, "limit": {"type": "integer"},
        "sort": {"type": "string", "enum": ["relevance", "date", "cited"]},
        "direction": {"type": "string", "enum": ["references", "cited_by"]}}, "required": ["query"]}
    fixed, problems = toolcalls.validate({"Query": "trp", "smile": "CCO", "limit": "5", "sort": "Date",
                                          "direction": "cited-by"}, schema)
    assert problems == [] and fixed == {"query": "trp", "smiles": "CCO", "limit": 5, "sort": "date",
                                        "direction": "cited_by"}
    # Unclear values are left for the tool; unrelated extra keys are kept.
    fixed, problems = toolcalls.validate({"query": "x", "sort": "banana", "project_id": 3}, schema)
    assert fixed["sort"] == "banana" and fixed["project_id"] == 3 and problems == []
    # A name already present is never overwritten by a near match.
    fixed, _ = toolcalls.validate({"query": "a", "querys": "b"}, schema)
    assert fixed["query"] == "a" and fixed["querys"] == "b"


def test_reusable_tools():
    from phonos_app.agent import tools

    assert tools.reusable(tools.TOOLS["paper_search"]) and tools.reusable(tools.TOOLS["uniprot_entry"])
    assert not tools.reusable(tools.TOOLS["library_add"]) and not tools.reusable(tools.TOOLS["get_job"])
    assert not tools.reusable(tools.TOOLS["wait_for_job"]) and not tools.reusable(tools.TOOLS["get_datetime"])
    assert not tools.reusable(None)


def test_runner_reuses_identical_reads_in_a_turn(env, monkeypatch):
    client, ids, login, pid = env
    from phonos_app.agent import runner, tools

    calls = []
    monkeypatch.setattr(tools.TOOLS["library_list"], "handler", lambda ctx, args: (calls.append(args), {"ok": True, "summary": "0 papers", "papers": []})[1])
    steps = [[("library_list", {"text": "x"})], [("library_list", {"text": "x"}), ("save_note", {"title": "t", "content": "c"})],
             [("library_list", {"text": "x"})], None]

    def fake_stream(info, messages, **kwargs):
        index = sum(1 for m in messages if m.get("role") == "assistant")
        step = steps[min(index, len(steps) - 1)]
        if step is None:
            yield {"type": "delta", "text": "done"}
            yield {"type": "done", "tool_calls": [], "usage": {"prompt_tokens": 5, "completion_tokens": 1}}
            return
        yield {"type": "done", "tool_calls": [
            {"id": f"c{index}_{i}", "type": "function", "function": {"name": n, "arguments": json.dumps(a)}}
            for i, (n, a) in enumerate(step)], "usage": {"prompt_tokens": 5, "completion_tokens": 1}}

    monkeypatch.setattr(runner, "stream_completion", fake_stream)
    assert client.put("/api/agent/settings", json={"base_url": "http://127.0.0.1:11434/v1", "model": "local",
                                                   "web_enabled": False, "max_steps": 10}).status_code == 200
    chat_id = client.post("/api/agent/chats", json={}).get_json()["chat"]["id"]
    body = client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": "go", "context": {}}).get_data(as_text=True)
    results = [json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: ")]
    lib_results = [r for r in results if r.get("type") == "tool_result" and r["name"] == "library_list"]
    assert len(lib_results) == 3 and all(r["ok"] for r in lib_results)
    # Step 1 ran, step 2 reused it, save_note (a write) cleared the cache, step 3 ran again.
    assert len(calls) == 2


# ---------------------------------------------------------------------------
# knowledge graph provenance, aliases, external databases
# ---------------------------------------------------------------------------
def test_graph_provenance_merge_and_audit(env):
    client, ids, login, pid = env
    status, data = _tool(client, "graph_upsert", {
        "nodes": [{"key": "protein:P69905", "label": "Protein", "name": "HBA1", "props": {"length": 142}},
                  {"key": "gene:HBA1", "label": "Gene", "name": "HBA1 gene", "props": {"chromosome": "16"}}],
        "edges": [{"src": "compound:CID2244", "dst": "protein:P69905", "rel": "BINDS", "confidence": 85,
                   "evidence": "P3:12"},
                  {"src": "gene:HBA1", "dst": "protein:P10000", "rel": "ENCODES"}]}, pid)
    assert status == 200 and data["result"]["ok"], data
    status, data = _tool(client, "graph_query", {"mode": "neighbors", "key": "protein:P69905"}, pid)
    edge = next(e for e in data["result"]["edges"] if e["rel"] == "BINDS")
    assert edge["confidence"] == 0.85 and edge["evidence"] == "P3:12"
    # An update without provenance keeps the earlier provenance.
    _tool(client, "graph_upsert", {"edges": [{"src": "compound:CID2244", "dst": "protein:P69905", "rel": "BINDS"}]}, pid)
    status, data = _tool(client, "graph_query", {"mode": "audit"}, pid)
    assert data["result"]["unsupported"] == 1 and data["result"]["examples"][0]["rel"] == "ENCODES"
    status, data = _tool(client, "graph_upsert", {"edges": [{"src": "a:b", "dst": "c:d", "rel": "X", "confidence": 3.5e3}]}, pid)
    assert data["result"]["ok"] is False or status >= 400

    status, data = _tool(client, "graph_merge", {"keep": "protein:P69905", "merge": ["gene:HBA1"]}, pid)
    assert data["result"]["ok"] and data["result"]["merged"] == ["gene:HBA1"] and data["result"]["edges_moved"] == 1
    status, data = _tool(client, "graph_query", {"mode": "node", "key": "gene:HBA1"}, pid)
    node = data["result"]["node"]
    assert node["key"] == "protein:P69905" and node["aliases"] == ["gene:HBA1"]
    assert node["props"]["length"] == 142 and node["props"]["chromosome"] == "16"
    # Writes to the old key land on the kept node; search finds it by alias.
    _tool(client, "graph_upsert", {"edges": [{"src": "gene:HBA1", "dst": "disease:thalassemia", "rel": "ASSOCIATED_WITH",
                                              "evidence": "PMID:1"}]}, pid)
    status, data = _tool(client, "graph_query", {"mode": "neighbors", "key": "protein:P69905"}, pid)
    assert any(e["rel"] == "ASSOCIATED_WITH" and e["src"] == "protein:P69905" for e in data["result"]["edges"])
    status, data = _tool(client, "graph_query", {"mode": "search", "text": "gene:hba"}, pid)
    assert [n["key"] for n in data["result"]["nodes"]] == ["protein:P69905"]
    snap = client.get(f"/api/agent/graph?project={pid}").get_json()
    assert next(n for n in snap["nodes"] if n["key"] == "protein:P69905")["aliases"] == ["gene:HBA1"]


def test_external_database_tools(env, monkeypatch):
    client, ids, login, pid = env
    from phonos_app.agent import db_tools

    responses = {
        "chembl/api/data/activity.json": {"activities": [
            {"activity_id": 7, "molecule_chembl_id": "CHEMBL941", "molecule_pref_name": "IMATINIB",
             "target_chembl_id": "CHEMBL1862", "target_pref_name": "ABL1", "standard_type": "IC50",
             "standard_relation": "=", "standard_value": "25", "standard_units": "nM", "pchembl_value": "7.60",
             "document_chembl_id": "CHEMBL1137930", "canonical_smiles": "Cc1ccc"}]},
        "string-db.org": [{"preferredName_A": "TP53", "preferredName_B": "MDM2", "score": 0.999, "escore": 0.99}],
        "alphafold.ebi.ac.uk/api/prediction": [{"entryId": "AF-P69905-F1", "uniprotAccession": "P69905",
                                                "globalMetricValue": 98.1, "pdbUrl": "https://alphafold.ebi.ac.uk/files/x.pdb",
                                                "latestVersion": 4, "uniprotDescription": "Hemoglobin alpha"}],
    }

    def fake_json(url):
        for needle, value in responses.items():
            if needle in url:
                return value
        raise AssertionError(url)

    monkeypatch.setattr(db_tools, "_get_json", fake_json)
    monkeypatch.setattr(db_tools, "_get_text", lambda url, accept="": "ATOM      1  N   VAL A   1      0.0 0.0 0.0  1.00 98.0           N\nEND\n")
    _web_on(client)
    status, data = _tool(client, "chembl_activities", {"target": "chembl1862", "add_to_graph": True}, pid)
    result = data["result"]
    assert result["ok"] and result["activities"][0]["pchembl"] == "7.60" and "Graph: 2 new nodes" in result["summary"]
    status, data = _tool(client, "string_interactions", {"proteins": "TP53", "add_to_graph": True}, pid)
    assert data["result"]["interactions"][0]["b"] == "MDM2"
    status, data = _tool(client, "graph_query", {"mode": "neighbors", "key": "target:CHEMBL1862"}, pid)
    edge = data["result"]["edges"][0]
    assert edge["rel"] == "ACTIVE_AGAINST" and edge["confidence"] == 0.76 and edge["evidence"].startswith("ChEMBL activity 7")
    status, data = _tool(client, "graph_query", {"mode": "neighbors", "key": "gene:TP53"}, pid)
    assert data["result"]["edges"][0]["confidence"] == 0.999
    status, data = _tool(client, "alphafold_entry", {"uniprot": "p69905", "show": True}, pid)
    assert data["result"]["prediction"]["mean_plddt"] == 98.1 and data["result"]["artifact"]["kind"] == "pdb"


# ---------------------------------------------------------------------------
# long-horizon work: journal, evidence, reports, chat summaries
# ---------------------------------------------------------------------------
def test_journal_evidence_and_report(env, monkeypatch):
    client, ids, login, pid = env
    _stub_literature(monkeypatch)
    _web_on(client)
    paper = _tool(client, "library_add", {"ids": ["arxiv:2401.01234"]}, pid)[1]["result"]["added"][0]["cite"]
    status, data = _tool(client, "journal_add", {"kind": "hypothesis", "title": "Diffusion refinement reaches <1.5 Å RMSD",
                                                  "refs": paper + ":3"}, pid)
    entry = data["result"]["entry"]
    assert entry["status"] == "open" and entry["ref"].startswith("J") and entry["refs"] == [paper + ":3"]
    _tool(client, "journal_add", {"kind": "decision", "title": "Use CHARMM36 for all runs"}, pid)
    _tool(client, "journal_add", {"kind": "todo", "title": "Run 3 replicas"}, pid)
    status, data = _tool(client, "journal_add", {"kind": "planet", "title": "x"}, pid)
    assert data["result"]["ok"] is False or status >= 400
    status, data = _tool(client, "evidence_add", {"claim": "Diffusion refinement reaches <1.5 Å RMSD",
                                                   "source": paper + ":3", "quote": "1.2 angstrom RMSD",
                                                   "confidence": 0.8}, pid)
    assert data["result"]["evidence"]["source_type"] == "library"
    _tool(client, "evidence_add", {"claim": "Diffusion refinement reaches <1.5 Å RMSD", "source": "job:42",
                                    "stance": "refutes", "confidence": 0.4}, pid)
    status, data = _tool(client, "evidence_list", {}, pid)
    claim = data["result"]["claims"][0]
    assert claim["supports"] == 1 and claim["refutes"] == 1
    status, data = _tool(client, "journal_update", {"entry": entry["ref"], "status": "supported",
                                                     "append": "Replicates agree."}, pid)
    assert data["result"]["entry"]["status"] == "supported" and "Replicates agree." in data["result"]["entry"]["body"]
    status, data = _tool(client, "journal_list", {"open_only": True}, pid)
    assert [e["title"] for e in data["result"]["entries"]] == ["Run 3 replicas"]

    status, data = _tool(client, "research_report", {"title": "Trp-cage refinement", "summary": "Mostly supported."}, pid)
    assert data["result"]["ok"] and data["result"]["artifact"]["kind"] == "markdown"
    from phonos_app.agent import journal_tools, graph as graph_mod

    with app.app_context():
        markdown, papers = journal_tools.build_report(get_db(), graph_mod.scope_key(project_id=pid, user_id=ids["wadmin"]),
                                                      title="R", summary="S")
    assert "## Hypotheses" in markdown and "## Evidence" in markdown and "## Decisions" in markdown
    assert "## Next steps" in markdown and "```bibtex" in markdown and len(papers) == 1

    # Routes and the prompt digest.
    data = client.get(f"/api/agent/journal?project={pid}").get_json()
    assert len(data["entries"]) == 3 and data["claims"][0]["refutes"] == 1
    created = client.post(f"/api/agent/journal?project={pid}", json={"kind": "question", "title": "Why?"}).get_json()
    qid = created["entry"]["id"]
    assert client.patch(f"/api/agent/journal/{qid}?project={pid}", json={"status": "done"}).get_json()["entry"]["status"] == "done"
    assert client.delete(f"/api/agent/journal/{qid}?project={pid}").status_code == 200
    report = client.get(f"/api/agent/report?project={pid}&title=Status")
    assert report.status_code == 200 and report.data.startswith(b"# Status")
    from phonos_app.agent import runner

    with app.app_context():
        block = runner.journal_context(get_db(), {"id": ids["wadmin"]}, type("S", (), {"project_id": pid})())
    assert "Run 3 replicas" in block and "Evidence log: 2" in block
    login("wother")
    assert client.get(f"/api/agent/journal?project={pid}").status_code in (400, 403)


def test_chat_summary_folds_old_turns(env):
    client, ids, login, pid = env
    from phonos_app.agent import chat_summary, store

    with app.app_context():
        db = get_db()
        chat = store.create_chat(db, ids["wadmin"], title="long")
        for n in range(5):
            store.add_message(db, chat["id"], "user", f"Question {n} about Trp-cage")
            store.add_message(db, chat["id"], "tool", json.dumps({"ok": True, "summary": f"looked up {n}"}),
                              tool_call_id=f"c{n}", name="paper_search")
            store.add_message(db, chat["id"], "assistant", f"Answer {n}: RMSD {n}.0 Å")
        # Window of 2 turns: turns 0-2 leave it; without a model the digest is kept.
        summary = chat_summary.update(db, chat["id"], ids["wadmin"], 2)
        assert summary["how"] == "digest" and "Question 0" in summary["text"] and "Answer 2" in summary["text"]
        assert "Question 3" not in summary["text"]
        first = summary["upto"]
        # Nothing new left the window: unchanged, no model call.
        calls = []
        again = chat_summary.update(db, chat["id"], ids["wadmin"], 2, complete=lambda s, t: calls.append(t) or "x")
        assert again["upto"] == first and calls == []
        store.add_message(db, chat["id"], "user", "Question 5")
        model = chat_summary.update(db, chat["id"], ids["wadmin"], 2,
                                    complete=lambda system, text: "Goal: fold Trp-cage. " + ("Question 3" in text) * "q3")
        assert model["how"] == "model" and model["text"] == "Goal: fold Trp-cage. q3" and model["upto"] > first
        assert "Earlier in this chat" in chat_summary.prompt_block(model) and chat_summary.prompt_block({}) == ""
        # A short chat has no summary.
        short = store.create_chat(db, ids["wadmin"], title="short")
        store.add_message(db, short["id"], "user", "hi")
        assert chat_summary.update(db, short["id"], ids["wadmin"], 8) is None


def test_runner_carries_the_summary_and_journal(env, monkeypatch):
    client, ids, login, pid = env
    from phonos_app.agent import runner

    seen = []

    def fake_stream(info=None, messages=None, **kwargs):
        seen.append(messages[0]["content"])
        yield {"type": "text", "text": f"answer {len(seen)}"}
        yield {"type": "done", "tool_calls": [], "usage": {"prompt_tokens": 5, "completion_tokens": 1}}

    monkeypatch.setattr(runner, "stream_completion", fake_stream)
    monkeypatch.setattr(runner, "_summary_writer", lambda db, **kw: (lambda system, text: "SUMMARY: " + text[:24]))
    assert client.put("/api/agent/settings", json={"base_url": "http://127.0.0.1:11434/v1", "model": "local",
                                                   "web_enabled": False, "max_steps": 4,
                                                   "history_turns": 2}).status_code == 200
    _tool(client, "journal_add", {"kind": "question", "title": "Which force field?"}, pid)
    chat_id = client.post("/api/agent/chats", json={"project_id": pid}).get_json()["chat"]["id"]
    for n in range(4):
        body = client.post(f"/api/agent/chats/{chat_id}/messages",
                           json={"message": f"turn {n}", "context": {}}).get_data(as_text=True)
    assert "Which force field?" in seen[0] and "Earlier in this chat" not in seen[1]
    # Turn 3 (index 2) is the first whose window no longer holds turn 0.
    assert "Earlier in this chat" in seen[2] and "SUMMARY: Earlier summary" in seen[2]
    assert "Earlier in this chat" in seen[-1]
    assert '"summarized": true' in body


@pytest.mark.parametrize("background", [True, False])
def test_turn_survives_a_closed_page(env, monkeypatch, background):
    import threading
    import time

    client, ids, login, pid = env
    from phonos_app.agent import runner

    gate = threading.Event()

    def fake_stream(**kwargs):
        yield {"type": "text", "text": "part one. "}
        gate.wait(5)
        yield {"type": "text", "text": "part two."}
        yield {"type": "done", "tool_calls": [], "usage": {"prompt_tokens": 5, "completion_tokens": 1}}

    monkeypatch.setattr(runner, "stream_completion", fake_stream)
    assert client.put("/api/agent/settings", json={"base_url": "http://127.0.0.1:11434/v1", "model": "local",
                                                   "web_enabled": False, "max_steps": 4,
                                                   "background_runs": background}).status_code == 200
    chat_id = client.post("/api/agent/chats", json={}).get_json()["chat"]["id"]
    response = client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": "go", "context": {}},
                           buffered=False)
    chunks = iter(response.response)
    next(chunks)  # the first ping: the turn is running
    response.close()  # the page goes away
    gate.set()
    run = None
    for _ in range(100):
        run = client.get(f"/api/agent/chats/{chat_id}/run").get_json()["run"]
        if run and run["status"] != "running":
            break
        time.sleep(0.05)
    messages = client.get(f"/api/agent/chats/{chat_id}").get_json()["messages"]
    answer = " ".join(m.get("content") or "" for m in messages if m["role"] == "assistant")
    if background:
        assert run["status"] == "done" and "part two." in answer
    else:
        assert run["status"] in ("stopped", "done") and "part two." not in answer
    # The chat is free for the next turn.
    gate.set()
    again = client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": "again"})
    assert again.status_code == 200 and "part two." in again.get_data(as_text=True)  # read to the end
