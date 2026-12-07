"""Copilot workbench: interface levels, schema migrations, the artifact side frame,
the paper library, the research journal / evidence log and history summaries."""
from __future__ import annotations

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
