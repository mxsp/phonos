"""Registry, worksheet and Pandora integration against a temporary project database."""
import os
from types import SimpleNamespace

import pytest

os.environ["ENABLE_COPILOT"] = "true"
from production.main import app
from production.database import init_db
from phonos_app.helpers.database import get_db
from phonos_app.agent.tools import ToolContext, ToolError, execute_tool, TOOLS, packs_for_turn

URL = "/api/projects/1/research"


@pytest.fixture
def client(tmp_path, monkeypatch):
    path = str(tmp_path / "registry.db")
    for key, value in dict(TESTING=True, DATABASE_FILE=path, DATABASE_URL="sqlite:///" + path).items():
        monkeypatch.setitem(app.config, key, value)
    with app.app_context():
        init_db()
        db = get_db()
        for uid, role in [(1, "Project Manager"), (2, "Project Viewer"), (3, "Project Contributor")]:
            db.execute("INSERT INTO users (id,user_id,username,is_admin) VALUES (%s,%s,%s,0)",
                       (uid, "u"+str(uid), "user"+str(uid)))
            db.execute("INSERT INTO projects (id,name,creator_id) VALUES (%s,%s,%s)", (uid, "P"+str(uid), uid))
            db.execute("INSERT INTO project_assignments (project_id,user_id,role) VALUES (1,%s,%s)", (uid, role))
            db.execute("INSERT INTO files (id,project_id,creator_id,name,path) VALUES (%s,%s,%s,'data.csv',%s)",
                       (uid, uid, uid, "/test/"+str(uid)))
        db.commit()
    c = app.test_client()
    with c.session_transaction() as s:
        s["user_id"] = 1
    yield c


def test_revisions_and_scoped_links(client):
    assert client.get(URL).json["writable"]
    sample = dict(kind="sample", title="Example", label="Shelf 3", links=["file:1"])
    response = client.post(URL, json=sample)
    assert response.status_code == 201, response.data
    item = response.json["record"]
    ref = URL + "/" + item["id"]
    edit = dict(sample, revision=1, state="Reserved")
    assert client.put(ref, json=edit).json["record"]["revision"] == 2
    assert client.put(ref, json=edit).status_code == 409
    assert [v["state"] for v in client.get(ref).json["history"]] == ["Reserved", "Available"]
    assert client.post(URL, json=dict(sample, links=["file:2"])).status_code == 400
    experiment = client.post(URL, json=dict(kind="experiment", title="Survey", links=["sample:"+item["id"]]))
    assert experiment.status_code == 201
    assert experiment.json["record"]["linked_revisions"] == {"sample:"+item["id"]: 2}
    assert len(client.get(URL).json["records"]) == 2
    assert client.get("/api/projects/2/research").status_code == 403
    with client.session_transaction() as s:
        s["user_id"] = 2
    assert client.get(URL).json["writable"] is False
    assert client.post(URL, json=sample).status_code == 403
    assert client.put(ref, json=edit).status_code == 403


def test_saved_worksheet_and_preview(client):
    book = {"columns": ["Temperature"], "raw": [["42"], ["=A1/2"]]}
    data = {"kind": "analysis", "title": "Private series", "worksheet": book}
    response = client.post(URL, json=data)
    assert response.status_code == 201, response.data
    item = response.json["record"]
    ref = URL + "/" + item["id"]
    assert "worksheet" not in item
    assert client.get(ref+"/worksheet").json["worksheet"] == book
    assert client.put(ref, json=dict(data, revision=1)).status_code == 400
    assert client.post(URL, json=dict(data, worksheet={"raw": [["a"], []], "columns": []})).status_code == 400
    with app.app_context():
        db = get_db()
        stored = db.execute("SELECT worksheet,details FROM research_records").fetchone()
        assert b"Temperature" not in bytes(stored["worksheet"])
        assert b"Private series" not in bytes(stored["details"])
        ctx = ToolContext(db, 3, extras={"scope": SimpleNamespace(project_id=1, writable=True)})
        args = {"record_id": item["id"]}
        assert "raw_preview" not in execute_tool(ctx, "registry_get", args)
        result = execute_tool(ctx, "registry_get", dict(args, preview=True))
        assert result["raw_preview"]["rows"] == book["raw"]
        stats = execute_tool(ctx, "registry_stats", dict(args, column=1))
        assert stats["statistics"]["mean"] == 42 and stats["statistics"]["sample_sd"] is None
        assert stats["excluded"]["formula"] == 1
        with pytest.raises(ToolError):
            execute_tool(ctx, "registry_stats", dict(args, column=2))
        from phonos_app.agent import boundary, page_context
        context = page_context.sanitize({"selection": [{"type":"registry","id":item["id"]}]})
        assert boundary.page_inside(db, 1, context)
        assert not boundary.page_inside(db, 2, context)
        assert "journal" in packs_for_turn("What changed?", context)


def test_pandora_permissions_and_history(client):
    from phonos_app.agent.autonomy import Autonomy, approval_reason
    assert approval_reason(Autonomy(level="smart"), TOOLS["registry_save"], {}, None)
    assert not approval_reason(Autonomy(level="auto"), TOOLS["registry_save"], {}, None)
    assert TOOLS["registry_save"].approval and TOOLS["registry_save"].mutates
    assert "journal" in packs_for_turn("Show samples and linked experiments")
    with app.app_context():
        ctx = ToolContext(get_db(), 3, extras={"personal_chat": True})
        args = {"kind":"experiment", "title":"Survey", "links":["file:1"]}
        with pytest.raises(ToolError):
            execute_tool(ctx, "registry_save", args)
        ctx.extras = {"scope": SimpleNamespace(project_id=1, writable=True)}
        with pytest.raises(ToolError):
            execute_tool(ctx, "registry_search", {"project_id":2})
        item = execute_tool(ctx, "registry_save", args)["record"]
        edit = {"record_id":item["id"], "revision":1, "state":"Completed"}
        assert execute_tool(ctx, "registry_save", edit)["record"]["revision"] == 2
        with pytest.raises(ToolError):
            execute_tool(ctx, "registry_save", edit)
        assert execute_tool(ctx, "registry_search", {"query":"survey"})["total"] == 1
        ctx.user_id = 2
        with pytest.raises(ToolError):
            execute_tool(ctx, "registry_save", args)
    assert client.get(URL).json["records"][0]["links"] == ["file:1"]


def test_pandora_offers_registry_by_scope():
    from phonos_app.agent.boundary import hidden_tools
    from phonos_app.agent.tools import schemas_for

    def offered(scope):
        tools = schemas_for(packs={"journal"}, exclude=hidden_tools(scope))
        return {spec["function"]["name"] for spec in tools if spec["function"]["name"].startswith("registry_")}

    assert not offered(None)
    readers = {"registry_get", "registry_search", "registry_stats"}
    assert offered(SimpleNamespace(writable=False)) == readers
    assert offered(SimpleNamespace(writable=True)) == readers | {"registry_save"}
