"""Smart level, Baller switch, per-chat subagent model and first-time setup of Copilot."""

from __future__ import annotations

import json
import os
import tempfile

import pytest

os.environ.setdefault("ENABLE_COPILOT", "true")

from production.database import init_db  # noqa: E402
from production.main import app  # noqa: E402
from phonos_app.helpers.database import get_db  # noqa: E402
from phonos_app.agent import autonomy, harness, locks, routing, runner, setup, store, tools  # noqa: E402
from phonos_app.agent import settings as agent_settings  # noqa: E402


def _free(level="smart", **kw):
    return autonomy.Autonomy(level, **kw)


def _ctx(**kw):
    kw.setdefault("extras", {"exec_backend": "sandbox", "sandbox_network": False})
    return tools.ToolContext(db=None, user_id=1, privilege_level=kw.pop("privilege_level", "smart"), **kw)


def _why(level, name, args=None, ctx=None, **kw):
    return autonomy.approval_reason(_free(level, **kw), tools.TOOLS[name], args or {}, ctx or _ctx())


# --------------------------------------------------------------------------- levels
def test_default_is_auto_run_and_older_choices_are_kept():
    assert autonomy.resolve({}, {}).level == "auto" and autonomy.resolve({}, {}).auto_run
    assert autonomy.resolve({"permission_default": "ask"}, {}).level == "ask"
    assert autonomy.resolve({}, {"permission": "ask"}).permission == "ask"
    assert autonomy.resolve({}, {}, {"write_mode": True}).auto_run
    assert autonomy.resolve({}, {"privilege_level": "ask"}, {"write_mode": True}).level == "ask"


def test_baller_gives_full_autonomy_and_returns_to_the_stored_level():
    prefs = {"privilege_level": "ask", "work_mode": "baller"}
    free = autonomy.resolve({}, prefs)
    assert free.baller and free.auto_run and free.level == "ui_pilot"
    assert runner.turn_steps({"max_steps": "10"}, free) == autonomy.BALLER_STEPS
    assert runner.turn_steps({"max_steps": "50"}, free) == 50
    assert autonomy.resolve({}, {**prefs, "work_mode": "semi"}).level == "ask"


def test_tour_never_gets_more_than_ask():
    free = autonomy.resolve({}, {"tour_mode": "onboarding", "work_mode": "baller", "superadmin": True}, None,
                            {"is_admin": True})
    assert free.level == "ask" and not free.superadmin and not free.baller


def test_superadmin_needs_an_admin():
    assert not autonomy.resolve({}, {"superadmin": True}, None, {"is_admin": False}).superadmin
    assert autonomy.resolve({}, {"superadmin": True}, None, {"is_admin": True}).superadmin


# --------------------------------------------------------------------------- approvals
def test_smart_runs_isolated_code_but_asks_when_it_is_not_isolated():
    assert _why("smart", "run_python") == ""
    assert _why("smart", "run_python", ctx=_ctx(extras={"exec_backend": "shell"}))
    assert _why("smart", "run_python", ctx=_ctx(extras={"exec_backend": "sandbox", "sandbox_network": True}))
    assert _why("smart", "phonos_cli") and _why("smart", "notebook_run") and _why("smart", "browser_click")
    assert _why("ask", "run_python") and not _why("auto", "phonos_cli")


def test_smart_shows_things_but_asks_before_using_the_page():
    for name in ("ui_navigate", "ui_highlight", "ui_inspect", "ui_tour"):
        assert _why("smart", name) == ""
    for name in ("ui_click", "ui_input", "ui_fill_form"):
        assert _why("smart", name) and _why("ui_pilot", name) == ""


def test_jobs_ask_only_when_the_input_leaves_the_server(monkeypatch):
    from phonos_app.agent import model_runs
    from phonos_app.helpers import model_location

    where = {"data_leaves": False, "label": "Local container"}
    endpoint = ["self_hosted"]
    monkeypatch.setattr(model_location, "resolve_run_location", lambda model, *a, **k: dict(where))
    monkeypatch.setattr(model_runs, "_endpoint_for", lambda model_id: (endpoint[0], ""))
    run = {"model_id": "esmfold-re"}
    assert _why("smart", "run_model", run) == ""
    assert _why("smart", "run_model", {**run, "custom_params": {"execution_backend": "nvidia_nim"}})
    assert _why("smart", "run_models", {"runs": [run, {**run, "custom_params": {"execution_backend": "nvidia_nim"}}]})
    endpoint[0] = "nvidia_cloud"          # a lab worker that calls NVIDIA's cloud
    assert _why("smart", "run_model", run)
    endpoint[0] = "self_hosted"
    where.update(data_leaves=True, label="NVIDIA NIM")
    assert "NVIDIA NIM" in _why("smart", "run_model", run)
    assert _why("auto", "run_model", run) == ""
    assert not autonomy.may_auto_submit(_ctx(), "esmfold-re", {}, where)
    assert autonomy.may_auto_submit(_ctx(), "esmfold-re", {}, {"data_leaves": False})
    assert not autonomy.may_auto_submit(_ctx(privilege_level="ask"), "esmfold-re", {}, {"data_leaves": False})
    assert not autonomy.may_auto_submit(_ctx(), "esmfold-re", {}, None)      # unknown location: ask


def test_what_cannot_be_undone_asks_at_every_level():
    for level in ("smart", "ask", "auto", "ui_pilot"):
        for extra in ({}, {"work_mode": "baller", "superadmin": True}):
            assert _why(level, "graph_delete", **extra)
            assert _why(level, "superadmin_container_remove", **extra)
            assert _why(level, "manage_library_model", {"action": "remove"}, **extra)
    assert _why("auto", "manage_library_model", {"action": "restart"}) == ""


# --------------------------------------------------------------------------- prompt
def test_prompt_states_the_real_limits():
    def build(prefs):
        return runner.system_prompt(None, {"username": "a"}, {"id": 1}, None, prefs=prefs, settings={"max_steps": "10"})

    smart, baller = build({"privilege_level": "smart"}), build({"work_mode": "baller"})
    assert "**Smart**" in smart and "permission mode: smart" in smart and "{permission}" not in smart
    assert "10 tool steps" in smart and "32 tool steps" in baller
    assert "2-4 helpers" in smart and "2-8 helpers" in baller
    assert "Level 3 — UI Pilot Playbook" in harness.rules_block(web_enabled=True, shell_ready=False, mode="auto",
                                                                privilege_level="ui_pilot")


def test_baller_may_send_eight_subagents():
    from phonos_app.agent.cowork_tools import parse_delegate_args

    tasks = {"tasks": [{"task": f"t{i}"} for i in range(8)]}
    assert len(parse_delegate_args("delegate_parallel", tasks, 8)) == 8
    with pytest.raises(tools.ToolError, match="2 to 4"):
        parse_delegate_args("delegate_parallel", tasks)


# --------------------------------------------------------------------------- HTTP
@pytest.fixture()
def env(monkeypatch, tmp_path):
    monkeypatch.setitem(app.config, "ENABLE_COPILOT_ENV", True)
    monkeypatch.setenv("PHONOS_DATA_DIR", str(tmp_path / "data"))
    for name in ("PHONOS_AGENT_API_KEY", "AGENT_API_KEY", "PHONOS_AGENT_BASE_URL", "GEMINI_API_KEY", "GOOGLE_API_KEY",
                 "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(locks, "redis_client", lambda: None)
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    app.config.update(TESTING=True, DATABASE_FILE=path, DATABASE_URL="sqlite:///" + path)
    from phonos_app.agent import db as agent_db

    agent_db._READY.clear()
    uids = {}
    with app.app_context():
        init_db()
        db = get_db()
        for name, admin in (("boss", 1), ("ann", 0)):
            db.execute("INSERT INTO users (user_id, username, plan, credits, is_admin, storage_quota, storage_used) "
                       "VALUES (%s, %s, %s, %s, %s, %s, %s)", (name, name, "free", 100, admin, 10_000_000, 0))
            uids[name] = db.execute("SELECT id FROM users WHERE username = %s", (name,)).fetchone()["id"]
        db.commit()

    def client(name):
        c = app.test_client()
        with c.session_transaction() as session:
            session.update(user_id=uids[name], username=name, is_admin=name == "boss")
        return c

    yield client
    agent_settings.model_cache_clear()
    try:
        os.unlink(path)
    except OSError:
        pass


def _provider(monkeypatch, models=("alpha", "beta"), broken=()):
    """A fake provider: lists ``models``; a model in ``broken`` refuses to answer."""
    from phonos_app.agent import llm

    seen = []

    def list_models(info, **kwargs):
        seen.append(("list", info["base_url"], info["api_key"]))
        return {"models": [{"id": m} for m in models], "hidden": 0}

    def stream(**kwargs):
        seen.append(("chat", kwargs["model"], kwargs["info"]["api_key"]))
        if kwargs["model"] in broken:
            raise llm.ProviderError("no access to this model", status=403)
        yield {"type": "text", "text": "ready"}

    monkeypatch.setattr(setup._providers, "list_models", list_models)
    monkeypatch.setattr(llm, "stream_completion", stream)
    return seen


def test_setup_connects_only_after_a_real_reply(env, monkeypatch):
    boss = env("boss")
    first = boss.get("/api/agent/setup").get_json()["setup"]
    assert first["ready"] is False and first["can_configure"] is True
    seen = _provider(monkeypatch, models=("a-broken", "b-works"), broken=("a-broken",))
    res = boss.post("/api/agent/setup/connect", json={"provider": "openai", "api_key": "sk-test-1234567890"})
    assert res.status_code == 200, res.get_json()
    data = res.get_json()
    assert data["model"] == "b-works" and data["setup"]["ready"] is True
    assert "sk-test" not in json.dumps(data)
    assert ("chat", "b-works", "sk-test-1234567890") in seen
    chat = boss.post("/api/agent/chats", json={}).get_json()["chat"]
    assert chat["model"] == "b-works"


def test_failed_setup_saves_nothing(env, monkeypatch):
    boss = env("boss")
    before = boss.get("/api/agent/settings").get_json()["settings"]
    _provider(monkeypatch, models=("x",), broken=("x",))
    res = boss.post("/api/agent/setup/connect", json={"provider": "openai", "api_key": "sk-test-1234567890"})
    assert res.status_code == 422 and "no access to this model" in res.get_json()["message"]
    assert boss.get("/api/agent/settings").get_json()["settings"] == before
    assert not any(k["stored"] for k in boss.get("/api/agent/keys").get_json()["keys"])


def test_old_endpoint_key_never_reaches_the_new_endpoint(env, monkeypatch):
    boss = env("boss")
    boss.put("/api/agent/settings", json={"base_url": "https://llm.example.org/v1", "model": "m", "api_key": "old-secret-key-1"})
    res = boss.post("/api/agent/setup/connect", json={"provider": "openai"})
    assert res.status_code == 422 and "API key" in res.get_json()["message"]
    seen = _provider(monkeypatch)
    res = boss.post("/api/agent/setup/connect", json={"provider": "custom", "base_url": "http://127.0.0.1:9999/v1"})
    assert res.status_code == 200, res.get_json()
    assert all(call[2] == "" for call in seen)
    assert boss.get("/api/agent/settings").get_json()["settings"]["main_key_stored"] is False


def test_setup_is_for_administrators(env):
    ann = env("ann")
    info = ann.get("/api/agent/setup").get_json()["setup"]
    assert info["can_configure"] is False and "keys" not in info and "base_url" not in info
    assert ann.get("/api/agent/setup/detect").status_code == 403
    assert ann.post("/api/agent/setup/connect", json={"provider": "openai", "api_key": "x" * 20}).status_code == 403


def test_user_defaults_start_new_chats_but_never_baller(env):
    ann = env("ann")
    prefs = ann.put("/api/agent/ui", json={"onboarding_seen": True, "defaults": {
        "privilege_level": "ask", "work_mode": "baller", "superadmin": True}}).get_json()["prefs"]
    assert prefs["defaults"] == {"privilege_level": "ask"} and prefs["onboarding_seen"] is True
    prefs = ann.put("/api/agent/ui", json={"defaults": {"sub_profile": "default", "sub_model": "tiny"}}).get_json()["prefs"]
    assert prefs["defaults"] == {"privilege_level": "ask", "sub_profile": "default", "sub_model": "tiny"}
    made = ann.post("/api/agent/chats", json={}).get_json()
    assert made["prefs"]["privilege_level"] == "ask" and made["prefs"]["sub_model"] == "tiny"


def test_subagent_model_per_chat(env):
    boss = env("boss")
    boss.put("/api/agent/settings", json={"base_url": "http://127.0.0.1:11434/v1", "model": "big",
                                          "subagent_roles": {"coder": {"model": "admin-coder"}}})
    chat_id = boss.post("/api/agent/chats", json={}).get_json()["chat"]["id"]
    url = f"/api/agent/chats/{chat_id}/prefs"
    assert boss.put(url, json={"sub_profile": "nope", "sub_model": "x"}).status_code == 422
    assert boss.put(url, json={"sub_profile": "default", "sub_model": "tiny"}).get_json()["prefs"]["sub_model"] == "tiny"
    with app.app_context():
        db = get_db()
        settings = agent_settings.read_settings(db)
        orch = routing.Route("default", "big")

        def models(prefs):
            extras = routing.tool_extras(db, routing.with_chat_agents(db, settings, prefs), orch)
            return extras["sub_model"], extras["sub_routes"]["coder"]["model"]

        assert models({}) == ("big", "admin-coder")
        assert models(store.get_prefs(db, chat_id)) == ("tiny", "tiny")
        assert models({"sub_profile": "removed", "sub_model": "stale"}) == ("big", "admin-coder")
    assert "sub_model" not in boss.put(url, json={"sub_profile": ""}).get_json()["prefs"]


def test_level_endpoint_keeps_the_older_switch_in_step(env):
    ann = env("ann")
    chat_id = ann.post("/api/agent/chats", json={}).get_json()["chat"]["id"]
    for level, write in (("auto", True), ("smart", False), ("ui_pilot", True), ("ask", False)):
        data = ann.put(f"/api/agent/chats/{chat_id}/prefs", json={"privilege_level": level}).get_json()
        assert data["chat"]["write_mode"] is write and data["prefs"]["privilege_level"] == level
    assert ann.put(f"/api/agent/chats/{chat_id}/prefs", json={"privilege_level": "god"}).status_code == 422


def test_new_defaults_high_effort_auto_run_baller_and_reviewer(env):
    boss, ann = env("boss"), env("ann")
    settings = boss.get("/api/agent/config").get_json()["settings"]
    assert settings["reasoning_effort"] == "high" and settings["permission_default"] == "auto"
    assert settings["work_mode_default"] == "baller" and settings["hindsight_review"] == "on"
    made = ann.post("/api/agent/chats", json={}).get_json()
    assert made["prefs"]["work_mode"] == "baller"
    assert ann.post("/api/agent/chats", json={"work_mode": "semi"}).get_json()["prefs"]["work_mode"] == "semi"
    # "off" is an explicit choice; an empty value is the default (high)
    assert boss.put("/api/agent/settings", json={"reasoning_effort": "off"}).get_json()["settings"]["reasoning_effort"] == "off"
    assert boss.put("/api/agent/settings", json={"reasoning_effort": ""}).get_json()["settings"]["reasoning_effort"] == "high"
    chat_id = made["chat"]["id"]
    assert ann.put(f"/api/agent/chats/{chat_id}/prefs", json={"effort": "off"}).status_code == 200
    # Superadmin stays an administrator's switch
    assert ann.put(f"/api/agent/chats/{chat_id}/prefs", json={"superadmin": True}).status_code == 403


def test_provider_is_hidden_from_non_admins_by_default(env):
    boss, ann = env("boss"), env("ann")
    boss.put("/api/agent/settings", json={"provider_label": "Secret Cloud", "base_url": "http://127.0.0.1:11434/v1",
                                          "model": "tiny"})
    seen = ann.get("/api/agent/config").get_json()
    text = json.dumps(seen)
    assert "Secret Cloud" not in text and "11434" not in text
    assert seen["settings"]["provider_hidden"] is True and seen["settings"]["model"] == "tiny"
    assert all(set(p) <= {"id", "label", "model", "fast_model", "main", "api_key_set"} for p in seen["profiles"])
    assert "Secret Cloud" not in json.dumps(ann.get("/api/agent/settings").get_json())
    assert "Secret Cloud" not in json.dumps(ann.get("/api/agent/setup").get_json())
    assert "Secret Cloud" in json.dumps(boss.get("/api/agent/config").get_json())
    boss.put("/api/agent/settings", json={"show_provider": True})
    assert "Secret Cloud" in json.dumps(ann.get("/api/agent/config").get_json())
