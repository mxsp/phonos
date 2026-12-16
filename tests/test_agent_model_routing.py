"""Copilot model routing: the orchestrator's and the agents' endpoint profile + model, each possibly on
another provider; settings validation, resolution and precedence, credentials per provider, the
tool-calling mode per endpoint, and the fallback when an agent's endpoint fails."""
from __future__ import annotations

import json
import os

import pytest

os.environ.setdefault("ENABLE_COPILOT", "true")

from phonos_app.agent import routing, subagents  # noqa: E402
from phonos_app.agent import settings as agent_settings  # noqa: E402
from phonos_app.agent.llm import ProviderError  # noqa: E402
from phonos_app.helpers.database import get_db  # noqa: E402
from production.main import app  # noqa: E402
from tests.test_agent_cowork import _chat, _events, _script, cowork  # noqa: E402,F401

CLOUD_KEY = "sk-cloud-secret-123"
LOCAL_KEY = "sk-local-secret-456"
CLOUD_URL = "https://cloud.example/v1"
LOCAL_URL = "http://127.0.0.1:11434/v1"


def _profiles(client):
    for payload in (
        {"id": "cloud", "label": "Cloud", "base_url": CLOUD_URL, "model": "cloud-big",
         "fast_model": "cloud-small", "api_key": CLOUD_KEY},
        {"id": "local", "label": "Local", "base_url": LOCAL_URL, "model": "qwen3:8b",
         "fast_model": "qwen3:1.7b", "api_key": LOCAL_KEY},
    ):
        assert client.post("/api/agent/profiles", json=payload).status_code == 200


def _save(client, **payload):
    response = client.put("/api/agent/settings", json=payload)
    assert response.status_code == 200, response.get_json()
    return response.get_json()


def _resolve(**overrides):
    """Settings as the runner reads them, with ``overrides`` on top (no HTTP)."""
    with app.app_context():
        db = get_db()
        settings = dict(agent_settings.read_settings(db), **overrides)
        orch = routing.orchestrator_default(db, settings)
        return orch, routing.agent_routes(db, settings, orch), settings


# ---------------------------------------------------------------------------
# settings validation
# ---------------------------------------------------------------------------
def test_settings_validation(cowork):
    client, _, login = cowork
    _profiles(client)
    put = lambda **kw: client.put("/api/agent/settings", json=kw)  # noqa: E731

    assert put(orchestrator_profile="nope").status_code == 400
    assert put(subagent_roles={"wizard": {"profile": "", "model": "m"}}).status_code == 400
    assert put(subagent_roles={"coder": {"profile": "nope", "model": "m"}}).status_code == 400
    assert put(subagent_roles=["coder"]).status_code == 400
    assert put(subagent_roles={"coder": "qwen"}).status_code == 400
    assert put(subagent_roles="{not json").status_code == 400
    # nothing of the rejected payloads was stored
    settings = client.get("/api/agent/settings").get_json()["settings"]
    assert settings["orchestrator_profile"] == "" and settings["subagent_roles"] == {}

    data = _save(client, orchestrator_profile="cloud", orchestrator_model="  cloud-big  ", subagent_profile="local",
                 subagent_roles={"coder": {"profile": "default", "model": "gemini-x"},
                                 "analyst": {"profile": "", "model": ""},      # empty = use the default agent
                                 "RESEARCHER": {"profile": "cloud", "model": "m" * 400}})
    settings = data["settings"]
    assert settings["orchestrator_profile"] == "cloud" and settings["orchestrator_model"] == "cloud-big"
    assert settings["subagent_profile"] == "local"
    assert set(settings["subagent_roles"]) == {"coder", "researcher"}
    assert settings["subagent_roles"]["coder"] == {"profile": "default", "model": "gemini-x"}
    assert len(settings["subagent_roles"]["researcher"]["model"]) == 160
    assert data["routes"]["orchestrator"]["label"] == "Cloud · cloud-big"

    # the main endpoint is stored as "" for the orchestrator; clearing works
    data = _save(client, orchestrator_profile="default", orchestrator_model="", subagent_roles={})
    assert data["settings"]["orchestrator_profile"] == "" and data["settings"]["subagent_roles"] == {}

    login("cosci")
    assert put(orchestrator_model="x").status_code == 403


def test_no_api_key_in_settings_config_or_routes(cowork):
    client, _, _ = cowork
    _profiles(client)
    _save(client, orchestrator_profile="cloud", subagent_profile="local",
          subagent_roles={"coder": {"profile": "cloud", "model": "cloud-small"}})
    for url in ("/api/agent/config", "/api/agent/settings", "/api/agent/profiles"):
        body = client.get(url).get_data(as_text=True)
        assert CLOUD_KEY not in body and LOCAL_KEY not in body, url
    config = client.get("/api/agent/config").get_json()
    assert config["routes"]["agents"]["coder"]["label"] == "Cloud · cloud-small"
    assert config["routes"]["roles"][0]["id"] in subagents.ROLES


# ---------------------------------------------------------------------------
# resolution: orchestrator
# ---------------------------------------------------------------------------
def test_orchestrator_precedence(cowork):
    client, _, _ = cowork
    _profiles(client)
    _save(client, orchestrator_profile="cloud", orchestrator_model="cloud-big", model="main-model")
    with app.app_context():
        db = get_db()
        settings = agent_settings.read_settings(db)
        # 1. the chat's own choice wins: another endpoint, or the same endpoint with another model
        own = routing.chat_route(db, settings, {"model": "qwen3:8b", "provider": "local"}, {})
        assert (own.profile, own.model, own.source) == ("local", "qwen3:8b", "chat")
        assert routing.chat_route(db, settings, {"model": "cloud-small", "provider": "cloud"}, {}).model == "cloud-small"
        # per-chat prefs (composer) beat the chat row's provider
        assert routing.chat_route(db, settings, {"model": "q", "provider": "cloud"}, {"profile": "local"}).profile == "local"
        # a chat on the main endpoint stays there (its label is not a profile id)
        main = routing.chat_route(db, settings, {"model": "main-model", "provider": "Google Gemini"}, {})
        assert (main.profile, main.model) == ("default", "main-model")
        # 2. nothing picked: the orchestrator default; "Default model" on its endpoint is its model
        assert routing.chat_route(db, settings, {"model": "", "provider": ""}, {}).label == "Cloud · cloud-big"
        assert routing.chat_route(db, settings, {"model": "", "provider": "cloud"}, {}).model == "cloud-big"
        # another endpoint's "Default model" is that endpoint's own
        assert routing.chat_route(db, settings, {"model": "", "provider": "local"}, {}).model == "qwen3:8b"
        # 3. no default configured: the main endpoint
        plain = dict(settings, orchestrator_profile="", orchestrator_model="")
        fallback = routing.chat_route(db, plain, {"model": "", "provider": ""}, {})
        assert (fallback.profile, fallback.model, fallback.source) == ("default", "main-model", "main endpoint")
        # a removed profile voids the default, model included
        gone = dict(settings, orchestrator_profile="vanished")
        assert routing.orchestrator_default(db, gone).profile == "default"
        assert routing.orchestrator_default(db, gone).model == "main-model"


def test_new_chats_start_on_the_orchestrator_default(cowork):
    client, _, _ = cowork
    _profiles(client)
    _save(client, orchestrator_profile="cloud", orchestrator_model="cloud-big", model="main-model")

    def create(**payload):
        data = client.post("/api/agent/chats", json=payload).get_json()
        assert data["prefs"].get("work_mode") == "baller"  # new chats start in Baller mode
        return data["chat"], {k: v for k, v in data["prefs"].items() if k != "work_mode"}

    chat, prefs = create()
    assert (chat["provider"], chat["model"], prefs) == ("cloud", "cloud-big", {"profile": "cloud"})
    # the composer's pick overrides it: another endpoint (its own default model) ...
    chat, prefs = create(provider="local")
    assert (chat["provider"], chat["model"], prefs) == ("local", "qwen3:8b", {"profile": "local"})
    # ... the main endpoint, explicitly ...
    chat, prefs = create(provider="default")
    assert chat["model"] == "main-model" and prefs == {} and chat["provider"] != "cloud"
    # ... or just another model on the default endpoint
    chat, _ = create(model="cloud-small")
    assert (chat["provider"], chat["model"]) == ("cloud", "cloud-small")
    # an unknown endpoint is not an override
    chat, _ = create(provider="nope")
    assert chat["provider"] == "cloud"
    # with no default configured nothing changes: the main endpoint
    _save(client, orchestrator_profile="", orchestrator_model="")
    chat, prefs = create()
    assert chat["model"] == "main-model" and prefs == {}


def test_a_chat_can_override_the_default_in_the_composer(cowork, monkeypatch):
    client, _, _ = cowork
    _profiles(client)
    _save(client, orchestrator_profile="cloud", orchestrator_model="cloud-big")
    import phonos_app.agent.runner as runner

    seen = []

    def fake(**kwargs):
        seen.append((kwargs["model"], kwargs["info"]["base_url"], kwargs["info"]["api_key"]))
        yield {"type": "text", "text": "hi"}
        yield {"type": "done", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(runner, "stream_completion", fake)
    chat_id = _chat(client)
    client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": "one"}).get_data()
    assert seen[-1] == ("cloud-big", CLOUD_URL, CLOUD_KEY)
    # the composer: switch the endpoint, then the model
    assert client.put(f"/api/agent/chats/{chat_id}/prefs", json={"profile": "local"}).status_code == 200
    client.patch(f"/api/agent/chats/{chat_id}", json={"model": "qwen3:1.7b"})
    client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": "two"}).get_data()
    assert seen[-1] == ("qwen3:1.7b", LOCAL_URL, LOCAL_KEY)


# ---------------------------------------------------------------------------
# resolution: agents
# ---------------------------------------------------------------------------
def test_agent_routes_use_roles_default_and_fast_models(cowork):
    client, _, _ = cowork
    _profiles(client)
    _save(client, orchestrator_profile="cloud", orchestrator_model="cloud-big", model="main-model")

    # nothing configured for agents: they follow the chat's endpoint and use its fast model
    orch, routes, _ = _resolve()
    assert (routes["default"].profile, routes["default"].model) == ("cloud", "cloud-small")
    assert {routes[r].label for r in subagents.ROLES} == {"Cloud · cloud-small"}

    # a default agent on another provider: its fast model, or an explicit one
    _save(client, subagent_profile="local")
    _, routes, _ = _resolve()
    assert (routes["default"].profile, routes["default"].model) == ("local", "qwen3:1.7b")
    _save(client, subagent_model="llama3.2:3b")
    _, routes, _ = _resolve()
    assert (routes["default"].profile, routes["default"].model) == ("local", "llama3.2:3b")

    # per role: an entry replaces the default as a unit
    _save(client, subagent_roles={
        "coder": {"profile": "default", "model": "gemini-pro"},     # the main endpoint, explicit model
        "researcher": {"profile": "cloud", "model": ""},            # an endpoint alone: its fast model
        "analyst": {"profile": "", "model": "qwen3:14b"},           # a model alone: the default agent's endpoint
    })
    orch, routes, _ = _resolve()
    assert (routes["coder"].profile, routes["coder"].model) == ("default", "gemini-pro")
    assert routes["coder"].profile_arg is None and routes["coder"].call()["profile_id"] is None
    assert (routes["researcher"].profile, routes["researcher"].model) == ("cloud", "cloud-small")
    assert (routes["analyst"].profile, routes["analyst"].model) == ("local", "qwen3:14b")
    assert (routes["summarizer"].profile, routes["summarizer"].model) == ("local", "llama3.2:3b")  # the default
    assert routes["coder"].source == "role coder" and routes["summarizer"].source == "agent default"
    # the orchestrator and the agents are on different providers
    assert orch.profile == "cloud" and routes["analyst"].profile == "local" and routes["coder"].profile == "default"


def test_agent_route_never_sends_one_providers_model_to_another(cowork):
    client, _, _ = cowork
    _profiles(client)
    # main endpoint as the explicit agent endpoint while the chat runs on "cloud": the main endpoint's
    # own model, not the chat's "cloud-big"
    _save(client, orchestrator_profile="cloud", orchestrator_model="cloud-big", subagent_profile="default",
          model="main-model")
    _, routes, _ = _resolve()
    assert (routes["default"].profile, routes["default"].model) == ("default", "main-model")
    # a role whose profile is gone falls back to the default agent instead of the main endpoint
    orch, routes, settings = _resolve(subagent_roles={"coder": {"profile": "vanished", "model": ""}})
    assert routes["coder"].profile == routes["default"].profile


def test_deleting_a_profile_clears_what_pointed_at_it(cowork):
    client, _, _ = cowork
    _profiles(client)
    _save(client, orchestrator_profile="cloud", orchestrator_model="cloud-big", subagent_profile="cloud",
          subagent_model="cloud-small", fallback_profile="cloud", fallback_model="cloud-big",
          subagent_roles={"coder": {"profile": "cloud", "model": "cloud-small"},
                          "analyst": {"profile": "local", "model": "qwen3:8b"}})
    assert client.delete("/api/agent/profiles/cloud").status_code == 200
    settings = client.get("/api/agent/settings").get_json()["settings"]
    assert (settings["orchestrator_profile"], settings["orchestrator_model"]) == ("", "")
    assert (settings["subagent_profile"], settings["subagent_model"]) == ("", "")
    assert (settings["fallback_profile"], settings["fallback_model"]) == ("", "")
    assert list(settings["subagent_roles"]) == ["analyst"]


# ---------------------------------------------------------------------------
# agents at run time: the right provider, credentials and tool mode; fallback
# ---------------------------------------------------------------------------
def _agent_provider(log, behaviour=None):
    """A fake ``llm.stream_completion`` for subagents that records which endpoint each call used."""

    def fake(**kwargs):
        system = kwargs["messages"][0]["content"]
        role = next((name for name in ("Coder", "Researcher", "Analyst", "Summarizer", "Helper") if name in system), "?")
        entry = {"role": role, "model": kwargs["model"], "base_url": kwargs["info"]["base_url"],
                 "api_key": kwargs["info"]["api_key"], "tools": kwargs.get("tools"), "system": system,
                 "n": len([e for e in log if e["role"] == role and e["base_url"] == kwargs["info"]["base_url"]]) + 1}
        log.append(entry)
        if behaviour:
            behaviour(entry)
        yield {"type": "text", "text": f"answer by {kwargs['model']}"}
        yield {"type": "done", "tool_calls": [], "usage": {"prompt_tokens": 1, "completion_tokens": 1}}

    return fake


def _run_agents(client, monkeypatch, tasks, *, settings, agent_stream, orchestrator_steps=None):
    """One chat turn in which the orchestrator delegates ``tasks`` in parallel; returns the SSE events."""
    import phonos_app.agent.llm as llm
    import phonos_app.agent.runner as runner

    _save(client, **settings)
    orchestrator_log = []
    script = _script(orchestrator_steps or [[("delegate_parallel", {"tasks": tasks})], "Both agents answered."])

    def orchestrator(**kwargs):
        orchestrator_log.append((kwargs["model"], kwargs["info"]["base_url"], kwargs["info"]["api_key"]))
        return script(**kwargs)

    monkeypatch.setattr(runner, "stream_completion", orchestrator)
    monkeypatch.setattr(llm, "stream_completion", agent_stream)
    chat_id = _chat(client)
    response = client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": "delegate please"})
    return _events(response.get_data(as_text=True)), orchestrator_log, chat_id


def test_each_agent_runs_on_its_own_provider_with_its_own_credentials(cowork, monkeypatch):
    client, _, _ = cowork
    _profiles(client)
    log = []
    events, orchestrator_log, chat_id = _run_agents(
        client, monkeypatch,
        [{"task": "write code", "role": "coder"}, {"task": "find papers", "role": "researcher"},
         {"task": "crunch numbers", "role": "analyst"}],
        settings={"orchestrator_profile": "cloud", "orchestrator_model": "cloud-big",
                  "subagent_profile": "local", "subagent_model": "",
                  "subagent_roles": {"coder": {"profile": "default", "model": "gemini-pro"},
                                     "analyst": {"profile": "cloud", "model": "cloud-small"}}},
        agent_stream=_agent_provider(log))

    # the orchestrator: the cloud provider, its model and key
    assert orchestrator_log[0] == ("cloud-big", CLOUD_URL, CLOUD_KEY)
    by_role = {entry["role"]: entry for entry in log}
    # coder: the main endpoint (Gemini by default) with the role's model, no stored key for it here
    assert by_role["Coder"]["model"] == "gemini-pro" and "generativelanguage" in by_role["Coder"]["base_url"]
    assert by_role["Coder"]["api_key"] not in (CLOUD_KEY, LOCAL_KEY)
    # researcher: no role entry -> the default agent on the local endpoint, that profile's fast model and key
    assert (by_role["Researcher"]["model"], by_role["Researcher"]["base_url"], by_role["Researcher"]["api_key"]) \
        == ("qwen3:1.7b", LOCAL_URL, LOCAL_KEY)
    # analyst: a second provider than the researcher, its own key
    assert (by_role["Analyst"]["model"], by_role["Analyst"]["base_url"], by_role["Analyst"]["api_key"]) \
        == ("cloud-small", CLOUD_URL, CLOUD_KEY)

    starts = {e["role"]: e for e in events if e["type"] == "subagent_start"}
    assert starts["coder"]["model"] == "gemini-pro" and starts["researcher"]["endpoint"] == "Local · qwen3:1.7b"
    assert starts["analyst"]["endpoint"] == "Cloud · cloud-small"
    assert all(e["ok"] for e in events if e["type"] == "subagent_done")
    assert events[-1]["type"] == "done"

    # no key anywhere in what the browser receives or what is stored
    body = json.dumps(events)
    assert CLOUD_KEY not in body and LOCAL_KEY not in body
    with app.app_context():
        db = get_db()
        stored = json.dumps([dict(r) for r in db.execute(
            "SELECT content, tool_calls FROM phonos_agent_messages WHERE chat_id = %s", (chat_id,)).fetchall()],
            default=str)
    assert CLOUD_KEY not in stored and LOCAL_KEY not in stored
    result = [e for e in events if e["type"] == "tool_result"][0]
    assert CLOUD_KEY not in json.dumps(result) and LOCAL_KEY not in json.dumps(result)


def test_a_failing_agent_endpoint_falls_back_to_the_chat_model(cowork, monkeypatch):
    client, _, _ = cowork
    _profiles(client)
    log = []

    def local_is_down(entry):
        if entry["base_url"] == LOCAL_URL:
            raise ProviderError("Connection refused", 502)

    events, orchestrator_log, _ = _run_agents(
        client, monkeypatch, [{"task": "a", "role": "researcher"}, {"task": "b", "role": "analyst"}],
        settings={"orchestrator_profile": "cloud", "orchestrator_model": "cloud-big", "subagent_profile": "local",
                  "subagent_roles": {"analyst": {"profile": "cloud", "model": "cloud-small"}}},
        agent_stream=_agent_provider(log, local_is_down))
    # the researcher tried local, then continued on the chat's endpoint and model
    researcher = [e for e in log if e["role"] == "Researcher"]
    assert [(e["base_url"], e["model"]) for e in researcher] == [(LOCAL_URL, "qwen3:1.7b"), (CLOUD_URL, "cloud-big")]
    notice = [e for e in events if e["type"] == "subagent_notice"]
    assert len(notice) == 1 and notice[0]["fallback"] and "Connection refused" in notice[0]["text"]
    assert notice[0]["model"] == "cloud-big"
    # the analyst's endpoint works: no fallback for it
    assert [e["base_url"] for e in log if e["role"] == "Analyst"] == [CLOUD_URL]
    result = [e for e in events if e["type"] == "tool_result"][0]
    assert result["ok"] is True and events[-1]["type"] == "done"
    done = {e["sub_id"]: e for e in events if e["type"] == "subagent_done"}
    assert all(e["ok"] for e in done.values()) and sum(1 for e in done.values() if e["fallback"]) == 1
    assert CLOUD_KEY not in json.dumps(events) and LOCAL_KEY not in json.dumps(events)


@pytest.mark.parametrize("failure", [ProviderError("bad key", 401, "auth"), ProviderError("no such model", 404, "not_found"),
                                     ProviderError("Overloaded", 529, "overloaded")])
def test_agent_fallback_covers_auth_missing_model_and_overload(cowork, monkeypatch, failure):
    client, ids, _ = cowork
    _profiles(client)
    log = []
    with app.app_context():
        _save(client, orchestrator_profile="cloud", subagent_profile="local")
        results = _delegate(ids, log, failure, tool_mode="auto")
    assert results[0]["ok"] and results[0]["fallback"]["to"] == "Cloud · cloud-big"
    assert results[0]["model"] == "cloud-big" and results[0]["endpoint"] == "Cloud · cloud-big"
    assert failure.detail[:20] in results[0]["fallback"]["reason"]


def _delegate(ids, log, failure, *, tool_mode, fallback=True, routes=None, monkeypatch=None):
    """Run one agent through ``subagents.run_many`` with the local endpoint failing with ``failure``."""
    import phonos_app.agent.llm as llm

    def fail_on_local(entry):
        if entry["base_url"] == LOCAL_URL:
            raise failure

    original = llm.stream_completion
    llm.stream_completion = _agent_provider(log, fail_on_local)
    try:
        with app.app_context():
            db = get_db()
            settings = agent_settings.read_settings(db)
            orch = routing.orchestrator_default(db, settings)
            table = {key: route.call() for key, route in routing.agent_routes(db, settings, orch).items()}
        user = {"id": ids["coadmin"], "is_admin": True, "username": "coadmin"}
        out = []
        for event in subagents.run_many(
                app=app, user=user, tasks=[{"task": "t", "role": "researcher"}], profile_id="local",
                model="qwen3:1.7b", web_enabled=False, reasoning_effort=None, should_stop=lambda: False,
                routes=routes or table, fallback=orch.call() if fallback else None, tool_mode=tool_mode):
            out.append(event)
        return out[-1]["results"]
    finally:
        llm.stream_completion = original


def test_agent_failure_without_fallback_is_reported_not_raised(cowork):
    client, ids, _ = cowork
    _profiles(client)
    _save(client, orchestrator_profile="cloud", subagent_profile="local")
    log = []
    failure = ProviderError("Connection refused", 502)
    results = _delegate(ids, log, failure, tool_mode="auto", fallback=False)
    assert results[0]["ok"] is False and "Local · qwen3:1.7b" in results[0]["error"] and "Connection refused" in results[0]["error"]
    assert "fallback" not in results[0] and len(log) == 1


def test_both_endpoints_failing_names_both(cowork, monkeypatch):
    client, ids, _ = cowork
    _profiles(client)
    _save(client, orchestrator_profile="cloud", subagent_profile="local")
    import phonos_app.agent.llm as llm

    def always_fail(**kwargs):
        raise ProviderError("down: " + kwargs["info"]["base_url"], 502)
        yield  # pragma: no cover - makes this a generator

    monkeypatch.setattr(llm, "stream_completion", always_fail)
    with app.app_context():
        db = get_db()
        settings = agent_settings.read_settings(db)
        orch = routing.orchestrator_default(db, settings)
        table = {key: route.call() for key, route in routing.agent_routes(db, settings, orch).items()}
    events = list(subagents.run_many(
        app=app, user={"id": ids["coadmin"], "is_admin": True, "username": "coadmin"},
        tasks=[{"task": "t", "role": "coder"}], profile_id=None, model="x", web_enabled=False,
        reasoning_effort=None, should_stop=lambda: False, routes=table, fallback=orch.call()))
    result = events[-1]["results"][0]
    assert result["ok"] is False
    assert "Cloud · cloud-big" in result["error"] and "Local · qwen3:1.7b" in result["error"]
    assert CLOUD_URL in result["error"] and LOCAL_URL in result["error"]
    assert CLOUD_KEY not in json.dumps(events) and LOCAL_KEY not in json.dumps(events)


def test_provider_errors_that_echo_a_key_are_scrubbed(cowork, monkeypatch):
    client, ids, _ = cowork
    _profiles(client)
    _save(client, orchestrator_profile="cloud", subagent_profile="local")
    import phonos_app.agent.llm as llm

    def rejects_and_echoes_the_key(**kwargs):
        key = kwargs["info"]["api_key"]
        raise ProviderError(f"Incorrect API key provided: {key}. Also sk-proj-abcdefghijkl0000", 401, "auth")
        yield  # pragma: no cover - makes this a generator

    monkeypatch.setattr(llm, "stream_completion", rejects_and_echoes_the_key)
    with app.app_context():
        db = get_db()
        settings = agent_settings.read_settings(db)
        orch = routing.orchestrator_default(db, settings)
        table = {key: route.call() for key, route in routing.agent_routes(db, settings, orch).items()}
    events = list(subagents.run_many(
        app=app, user={"id": ids["coadmin"], "is_admin": True, "username": "coadmin"},
        tasks=[{"task": "t", "role": "coder"}], profile_id=None, model="x", web_enabled=False,
        reasoning_effort=None, should_stop=lambda: False, routes=table, fallback=orch.call()))
    body = json.dumps(events)
    assert "Incorrect API key provided" in body  # the message is kept ...
    assert CLOUD_KEY not in body and LOCAL_KEY not in body and "sk-proj-abcdefghijkl0000" not in body  # ... the keys are not
    assert events[-1]["results"][0]["ok"] is False


def test_no_fallback_after_the_agent_started_answering(cowork, monkeypatch):
    client, ids, _ = cowork
    _profiles(client)
    _save(client, orchestrator_profile="cloud", subagent_profile="local")
    import phonos_app.agent.llm as llm

    calls = []

    def breaks_mid_stream(**kwargs):
        calls.append(kwargs["info"]["base_url"])
        yield {"type": "text", "text": "half an ans"}
        raise ProviderError("stream reset", 502)

    monkeypatch.setattr(llm, "stream_completion", breaks_mid_stream)
    with app.app_context():
        db = get_db()
        settings = agent_settings.read_settings(db)
        orch = routing.orchestrator_default(db, settings)
        table = {key: route.call() for key, route in routing.agent_routes(db, settings, orch).items()}
    events = list(subagents.run_many(
        app=app, user={"id": ids["coadmin"], "is_admin": True, "username": "coadmin"},
        tasks=[{"task": "t", "role": "coder"}], profile_id=None, model="x", web_enabled=False,
        reasoning_effort=None, should_stop=lambda: False, routes=table, fallback=orch.call()))
    # repeating a streamed answer on another model would show it twice
    assert calls == [LOCAL_URL]  # the coder's own endpoint, once
    final_res = [e for e in events if e["type"] == "_results"][-1]["results"][0]
    assert final_res["ok"] is False and final_res["partial"] is True and final_res["salvaged"] is True
    assert "half an ans" in final_res["answer"]
    assert events[-1]["results"][0]["ok"] is False and "stream reset" in events[-1]["results"][0]["error"]


def test_agent_tool_calling_mode_is_per_endpoint(cowork):
    client, ids, _ = cowork
    _profiles(client)
    _save(client, orchestrator_profile="cloud", subagent_profile="local")
    routing.TEXT_MODE.clear()
    log = []
    no_tools = ProviderError("local model does not support tools", 400, "tools_unsupported")

    def local_has_no_tools(entry):
        if entry["base_url"] == LOCAL_URL and entry["tools"]:
            raise no_tools

    import phonos_app.agent.llm as llm

    original = llm.stream_completion
    llm.stream_completion = _agent_provider(log, local_has_no_tools)
    try:
        def run(tool_mode, role="researcher", table=None):
            with app.app_context():
                db = get_db()
                settings = agent_settings.read_settings(db)
                orch = routing.orchestrator_default(db, settings)
                table = table or {key: route.call() for key, route in routing.agent_routes(db, settings, orch).items()}
            events = list(subagents.run_many(
                app=app, user={"id": ids["coadmin"], "is_admin": True, "username": "coadmin"},
                tasks=[{"task": "t", "role": role}], profile_id=None, model="x", web_enabled=False,
                reasoning_effort=None, should_stop=lambda: False, routes=table, fallback=orch.call(),
                tool_mode=tool_mode))
            return events[-1]["results"][0]

        # auto: native tools rejected -> the text protocol on the same endpoint, remembered for that endpoint only
        result = run("auto")
        assert result["ok"] and result["model"] == "qwen3:1.7b" and "fallback" not in result
        local_calls = [e for e in log if e["base_url"] == LOCAL_URL]
        assert local_calls[0]["tools"] and local_calls[1]["tools"] is None
        assert "<tool_call" in local_calls[1]["system"]
        assert routing.text_mode_key("local", LOCAL_URL, "qwen3:1.7b") in routing.TEXT_MODE
        assert not any(CLOUD_URL in key for key in routing.TEXT_MODE)
        # the next run starts in text mode for the local endpoint and sends no tools at all
        log.clear()
        assert run("auto")["ok"] and log[0]["tools"] is None and len(log) == 1
        # the same model id on another provider is a different entry: it keeps native tools
        log.clear()
        same_model_elsewhere = {"researcher": {"profile_id": "cloud", "model": "qwen3:1.7b", "label": "Cloud · qwen3:1.7b"}}
        assert run("auto", table=same_model_elsewhere)["ok"]
        assert log[0]["base_url"] == CLOUD_URL and log[0]["tools"]
        # native only: no silent switch, the error is reported (and the chat model takes over)
        routing.TEXT_MODE.clear()
        log.clear()
        result = run("native")
        assert result["fallback"]["to"] == "Cloud · cloud-big" and log[0]["tools"]
        # text only: text protocol from the first call, nothing is sent natively
        log.clear()
        assert run("text")["ok"] and log[0]["tools"] is None and "<tool_call" in log[0]["system"]
    finally:
        llm.stream_completion = original
        routing.TEXT_MODE.clear()


def test_manual_tool_runs_get_the_same_routes(cowork):
    client, _, _ = cowork
    _profiles(client)
    _save(client, orchestrator_profile="cloud", subagent_profile="local",
          subagent_roles={"coder": {"profile": "cloud", "model": "cloud-small"}})
    with app.app_context():
        db = get_db()
        settings = agent_settings.read_settings(db)
        extras = routing.tool_extras(db, settings, routing.orchestrator_default(db, settings))
    assert extras["sub_routes"]["coder"]["profile_id"] == "cloud" and extras["sub_routes"]["coder"]["model"] == "cloud-small"
    assert extras["sub_routes"]["default"]["profile_id"] == "local"
    assert extras["sub_fallback"]["profile_id"] == "cloud" and extras["sub_fallback"]["model"] == "cloud-big"
    assert extras["sub_profile"] == "local" and extras["sub_model"] == "qwen3:1.7b"
    assert CLOUD_KEY not in json.dumps(extras) and LOCAL_KEY not in json.dumps(extras)
