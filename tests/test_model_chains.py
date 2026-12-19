"""Multi-provider model selection: fallback chains (aliases, tiers, global), the safe main-endpoint
switch, ``endpoint|model`` tier targets, the route check and "key → endpoint"."""
from __future__ import annotations

import json
import os

import pytest

os.environ.setdefault("ENABLE_COPILOT", "true")

from phonos_app.agent import model_aliases, routing, subagents, tiers  # noqa: E402
from phonos_app.agent import router_models  # noqa: E402,F401 - registers the routes under test
from phonos_app.agent import settings as agent_settings  # noqa: E402
from phonos_app.agent.llm import ProviderError  # noqa: E402
from phonos_app.helpers.database import get_db  # noqa: E402
from production.main import app  # noqa: E402
from tests.test_agent_cowork import _chat, _events, _script, cowork  # noqa: E402,F401
from tests.test_agent_model_routing import (  # noqa: E402
    CLOUD_KEY, CLOUD_URL, LOCAL_KEY, LOCAL_URL, _agent_provider, _profiles, _save,
)

CLOUD2_URL = "https://cloud2.example/v1"


def _three_profiles(client):
    _profiles(client)
    assert client.post("/api/agent/profiles", json={
        "id": "cloud2", "label": "Cloud2", "base_url": CLOUD2_URL, "model": "c2-big", "api_key": "sk-c2-secret-789",
    }).status_code == 200


def _settings():
    with app.app_context():
        return agent_settings.read_settings(get_db())


HELIOS = {"id": "helios", "name": "Helios", "profile": "local", "model": "qwen3:1.7b",
          "fallbacks": [{"profile": "cloud2", "model": "c2-small"}, {"profile": "cloud", "model": "cloud-small"}]}


# ---------------------------------------------------------------------------
# aliases with fallbacks
# ---------------------------------------------------------------------------
def test_alias_fallbacks_are_cleaned():
    parsed = model_aliases.parse([{
        "name": "Helios", "profile": "local", "model": "m1",
        "fallbacks": [{"profile": "local", "model": "m1"},            # same as primary: dropped
                      {"profile": "cloud", "model": "m2"},
                      {"profile": "cloud", "model": "m2"},            # duplicate
                      {"profile": "alias", "model": "alias:x"},       # never another alias
                      {"profile": "", "model": "m3"},                 # main endpoint
                      {"model": ""}],
    }])
    assert parsed[0]["fallbacks"] == [{"profile": "cloud", "model": "m2"}, {"profile": "default", "model": "m3"}]


def test_alias_route_carries_its_chain_and_skips_removed_endpoints(cowork):
    client, _, _ = cowork
    _three_profiles(client)
    _save(client, model_aliases=[HELIOS])
    with app.app_context():
        db = get_db()
        settings = agent_settings.read_settings(db)
        route = routing.route_for(db, settings, "alias", "alias:helios", "test")
        assert (route.profile, route.model) == ("local", "qwen3:1.7b")
        assert [(r.profile, r.model) for r in route.fallbacks] == [("cloud2", "c2-small"), ("cloud", "cloud-small")]
        call = route.call()
        assert [f["profile_id"] for f in call["fallbacks"]] == ["cloud2", "cloud"]
        assert "fallbacks" not in call["fallbacks"][0]
    # the primary endpoint goes away: the first fallback takes over
    assert client.delete("/api/agent/profiles/local").status_code == 200
    with app.app_context():
        db = get_db()
        route = routing.route_for(db, agent_settings.read_settings(db), "alias", "alias:helios", "test")
        assert (route.profile, route.model) == ("cloud2", "c2-small")
        settings = agent_settings.read_settings(db)
        chat = routing.chat_route(db, settings, {"model": "alias:helios", "provider": "alias"}, {})
        assert (chat.profile, chat.model) == ("cloud2", "c2-small")
        pinned = routing.with_chat_agents(db, settings, {"sub_profile": "alias", "sub_model": "alias:helios"})
        assert routing.agent_default(db, pinned, chat).profile == "cloud2"
        assert tiers.resolve_plan(db, settings, chat).economy.model == "c2-small"
        assert [(r.profile, r.model) for r in route.fallbacks] == [("cloud", "cloud-small")]


# ---------------------------------------------------------------------------
# the global fallback chain
# ---------------------------------------------------------------------------
def test_fallback_chain_saves_mirrors_and_validates(cowork):
    client, _, _ = cowork
    _three_profiles(client)
    data = _save(client, fallback_chain=[{"profile": "cloud", "model": "cloud-big"},
                                         {"profile": "cloud2", "model": "c2-big"},
                                         {"profile": "alias", "model": "helios"}])
    s = data["settings"]
    assert s["fallback_chain"] == [{"profile": "cloud", "model": "cloud-big"}, {"profile": "cloud2", "model": "c2-big"},
                                   {"profile": "alias", "model": "alias:helios"}]
    assert (s["fallback_profile"], s["fallback_model"]) == ("cloud", "cloud-big")
    assert [r["model"] for r in data["routes"]["fallback_chain"]] == ["cloud-big", "c2-big"]  # alias not defined
    bad = client.put("/api/agent/settings", json={"fallback_chain": [{"profile": "nope", "model": "x"}]})
    assert bad.status_code == 400
    # an older client edits the single fallback: it becomes the head, the rest stays
    s = _save(client, fallback_profile="local", fallback_model="qwen3:8b")["settings"]
    assert [e["model"] for e in s["fallback_chain"]] == ["qwen3:8b", "c2-big", "alias:helios"]
    # deleting an endpoint prunes it from the chain
    assert client.delete("/api/agent/profiles/cloud2").status_code == 200
    assert [e["model"] for e in _settings()["fallback_chain"]] == ["qwen3:8b", "alias:helios"]


def test_chain_for_orders_alias_chain_then_global_and_dedups(cowork):
    client, _, _ = cowork
    _three_profiles(client)
    _save(client, model_aliases=[HELIOS],
          fallback_chain=[{"profile": "cloud", "model": "cloud-small"}, {"profile": "cloud", "model": "cloud-big"}])
    with app.app_context():
        db = get_db()
        settings = agent_settings.read_settings(db)
        orch = routing.route_for(db, settings, "alias", "alias:helios", "chat")
        chain = routing.chain_for(db, settings, orch)
        assert [(r.profile, r.model) for r in chain] == [
            ("cloud2", "c2-small"), ("cloud", "cloud-small"), ("cloud", "cloud-big")]
        dicts = routing.chain_dicts(db, settings, orch.call(), {"profile_id": "cloud2", "model": "c2-small"})
        assert [(d["profile_id"], d["model"]) for d in dicts] == [
            ("cloud2", "c2-small"), ("cloud", "cloud-small"), ("cloud", "cloud-big")]


def test_a_helper_walks_its_whole_chain_across_providers(cowork):
    client, ids, _ = cowork
    _three_profiles(client)
    _save(client, model_aliases=[HELIOS], orchestrator_profile="cloud", subagent_profile="alias",
          subagent_model="alias:helios")
    log = []

    def first_two_fail(entry):
        if entry["base_url"] in (LOCAL_URL, CLOUD2_URL):
            raise ProviderError("quota exceeded" if entry["base_url"] == CLOUD2_URL else "no such model", 404, "not_found")

    import phonos_app.agent.llm as llm

    original = llm.stream_completion
    llm.stream_completion = _agent_provider(log, first_two_fail)
    try:
        with app.app_context():
            db = get_db()
            settings = agent_settings.read_settings(db)
            orch = routing.orchestrator_default(db, settings)
            table = {k: r.call() for k, r in routing.agent_routes(db, settings, orch).items()}
        events = list(subagents.run_many(
            app=app, user={"id": ids["coadmin"], "is_admin": True, "username": "coadmin"},
            tasks=[{"task": "t", "role": "researcher"}], profile_id=None, model="x", web_enabled=False,
            reasoning_effort=None, should_stop=lambda: False, routes=table, fallback=orch.call()))
    finally:
        llm.stream_completion = original
    result = events[-1]["results"][0]
    assert [(e["base_url"], e["model"]) for e in log] == [
        (LOCAL_URL, "qwen3:1.7b"), (CLOUD2_URL, "c2-small"), (CLOUD_URL, "cloud-small")]
    assert result["ok"] and result["model"] == "cloud-small"
    assert result["fallback"]["from"].startswith("Helios") and result["fallback"]["hops"] == 2
    notices = [e for e in events if e.get("type") == "subagent_notice"]
    assert len(notices) == 2 and "continuing on" in notices[1]["text"]
    blob = json.dumps(events)
    assert CLOUD_KEY not in blob and LOCAL_KEY not in blob and "sk-c2-secret-789" not in blob


def test_the_orchestrator_moves_on_when_its_model_is_missing(cowork, monkeypatch):
    """The bug seen on :5041: a model id sent to a provider that does not have it (HTTP 404)."""
    client, _, _ = cowork
    _three_profiles(client)
    _save(client, orchestrator_profile="local", orchestrator_model="subq-savant-1.4-free",
          fallback_chain=[{"profile": "cloud2", "model": "c2-big"}, {"profile": "cloud", "model": "cloud-big"}])
    import phonos_app.agent.runner as runner

    calls = []
    script = _script(["Hello from the chain."])

    def orchestrator(**kwargs):
        calls.append((kwargs["info"]["base_url"], kwargs["model"]))
        if kwargs["info"]["base_url"] in (LOCAL_URL, CLOUD2_URL):
            raise ProviderError("models/x is not found", 404, "not_found")
        return script(**kwargs)

    monkeypatch.setattr(runner, "stream_completion", orchestrator)
    chat_id = _chat(client)
    response = client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": "hi"})
    events = _events(response.get_data(as_text=True))
    assert calls[:3] == [(LOCAL_URL, "subq-savant-1.4-free"), (CLOUD2_URL, "c2-big"), (CLOUD_URL, "cloud-big")]
    notices = [e["text"] for e in events if e["type"] == "notice" and "fallback model" in e.get("text", "")]
    assert len(notices) == 2 and "1 more in the fallback chain" in notices[0]
    done = [e for e in events if e["type"] == "done"][-1]
    assert done.get("stats", done).get("fallback", True)


# ---------------------------------------------------------------------------
# switching the main endpoint keeps routes on their provider
# ---------------------------------------------------------------------------
def test_switching_the_main_endpoint_keeps_routes_on_the_old_provider(cowork):
    client, _, _ = cowork
    _profiles(client)
    _save(client, base_url="https://opencode.ai/zen/go/v1", provider_label="OpenCode Go", model="kimi-k3",
          orchestrator_model="subq-savant-1.4-free", subagent_model="subq-savant-1.4-free",
          fallback_model="subq-savant-1.4-free", hindsight_model="", helios_model="",
          subagent_roles={"coder": {"profile": "", "model": "kimi-k3"}},
          model_aliases=[{"name": "Prometheus", "profile": "default", "model": "kimi-k3.1-pro"}],
          tier_helios="deepseek-v4.1-flash",
          user_models=[{"profile": "default", "model": "kimi-k3"}, {"profile": "cloud", "model": "cloud-big"}])
    data = _save(client, base_url="https://generativelanguage.googleapis.com/v1beta/openai",
                 provider_label="Google Gemini", model="gemini-3.5-flash")
    switch = data["settings"]["main_switch"]
    kept = switch["profile"]
    assert switch["created"] and kept.startswith("opencode")
    s = data["settings"]
    assert (s["orchestrator_profile"], s["orchestrator_model"]) == (kept, "subq-savant-1.4-free")
    assert (s["subagent_profile"], s["fallback_profile"]) == (kept, kept)
    assert s["subagent_roles"]["coder"]["profile"] == kept
    assert s["model_aliases"][0]["profile"] == kept
    assert s["tier_helios"] == f"{kept}|deepseek-v4.1-flash"
    assert {(u["profile"], u["model"]) for u in s["user_models"]} == {(kept, "kimi-k3"), ("cloud", "cloud-big")}
    assert any("Orchestrator" in line for line in switch["moved"])
    with app.app_context():
        prof = agent_settings.get_profile(get_db(), kept)
    assert prof["base_url"] == "https://opencode.ai/zen/go/v1" and prof["model"] == "kimi-k3"
    # the main endpoint itself moved on; the routes resolve on the old provider
    assert data["routes"]["orchestrator"]["profile"] == kept
    # same URL again: nothing moves
    again = _save(client, base_url="https://generativelanguage.googleapis.com/v1beta/openai/", model="gemini-4-helium")
    assert "main_switch" not in again["settings"]


def test_settings_set_in_the_same_save_are_not_moved(cowork):
    client, _, _ = cowork
    _save(client, base_url="https://opencode.ai/zen/go/v1", model="kimi-k3", orchestrator_model="kimi-k3",
          subagent_model="")
    data = _save(client, base_url="https://api.groq.com/openai/v1", model="llama-4", orchestrator_model="llama-4")
    s = data["settings"]
    assert s["orchestrator_profile"] == "" and s["orchestrator_model"] == "llama-4"
    assert "main_switch" not in s  # nothing else named a model on the old endpoint


# ---------------------------------------------------------------------------
# tiers
# ---------------------------------------------------------------------------
def test_tier_targets_accept_endpoint_and_model(cowork):
    client, _, _ = cowork
    _three_profiles(client)
    assert client.put("/api/agent/settings", json={"tier_helios": "nope|m"}).status_code == 400
    _save(client, tier_helios="local|qwen3:1.7b", tier_prometheus="cloud|cloud-big")
    with app.app_context():
        db = get_db()
        settings = agent_settings.read_settings(db)
        plan = tiers.resolve_plan(db, settings, routing.orchestrator_default(db, settings))
    assert plan.enabled and (plan.economy.profile, plan.economy.model) == ("local", "qwen3:1.7b")
    assert (plan.frontier.profile, plan.frontier.model) == ("cloud", "cloud-big")
    assert plan.public()["warnings"] == []


def test_tier_warnings_explain_why_the_policy_is_off(cowork):
    client, _, _ = cowork
    _profiles(client)
    _save(client, model_aliases=[{"name": "prometheus", "profile": "cloud", "model": "cloud-big"}])
    tier = client.get("/api/agent/tiers").get_json()["tiers"]
    assert tier["enabled"] is False and tier["source"] == "no Helios tier configured"
    assert "Helios" in tier["warnings"][0]
    _save(client, model_aliases=[{"name": "Helios", "profile": "cloud", "model": "cloud-big",
                                  "fallbacks": [{"profile": "local", "model": "qwen3:1.7b"}]},
                                 {"name": "Prometheus", "profile": "cloud", "model": "cloud-big"}])
    tier = client.get("/api/agent/tiers").get_json()["tiers"]
    assert tier["enabled"] and tier["prometheus"] is None and "same model" in tier["warnings"][0]
    assert tier["helios"]["fallbacks"][0]["model"] == "qwen3:1.7b"


# ---------------------------------------------------------------------------
# route check and key → endpoint
# ---------------------------------------------------------------------------
def test_route_check_flags_unlisted_models_and_rescued_routes(cowork, monkeypatch):
    client, _, login = cowork
    _three_profiles(client)
    _save(client, orchestrator_profile="local", orchestrator_model="ghost-model",
          fallback_chain=[{"profile": "cloud", "model": "cloud-big"}], hindsight_review="off",
          helios_visualizer="off", model_aliases=[HELIOS], subagent_profile="cloud2", subagent_model="c2-big")
    listed = {LOCAL_URL: ["qwen3:1.7b", "qwen3:8b"], CLOUD_URL: ["cloud-big", "cloud-small"]}

    def fake_fetch(db, *, refresh=False, profile_id=None, include_all=False):
        info = agent_settings.provider(db, profile_id)
        if info["base_url"] not in listed:
            raise agent_settings.SettingsError("HTTP 503 from the endpoint")
        return {"models": [{"id": "models/" + m if "big" in m else m} for m in listed[info["base_url"]]]}

    monkeypatch.setattr(agent_settings, "fetch_models_full", fake_fetch)
    data = client.get("/api/agent/routes/check").get_json()
    items = {i["id"]: i for i in data["items"]}
    orch = items["orchestrator"]
    assert orch["status"] == "degraded" and orch["primary"]["status"] == "unlisted"
    assert orch["chain"][0]["model"] == "cloud-big" and orch["chain"][0]["status"] == "ok"
    assert items["agent"]["status"] == "broken" and items["agent"]["primary"]["status"] == "unreachable"
    assert items["alias:helios"]["status"] == "ok"
    assert items["alias:helios"]["chain"][0]["status"] == "unreachable"
    assert data["problems"] == 2
    assert data["endpoints"]["cloud"]["models"] == 2 and "_ids" not in data["endpoints"]["cloud"]
    assert CLOUD_KEY not in json.dumps(data)
    login("cosci")
    assert client.get("/api/agent/routes/check").status_code == 403


def test_a_stored_key_becomes_an_endpoint_in_one_step(cowork):
    client, _, login = cowork
    assert client.post("/api/agent/keys/opencode-go/endpoint").status_code == 400  # no key yet
    assert client.put("/api/agent/keys/opencode-go", json={"api_key": "sk-ocg-secret-000"}).status_code == 200
    row = next(k for k in client.get("/api/agent/keys").get_json()["keys"] if k["id"] == "opencode-go")
    assert row["endpoints"] == []
    data = client.post("/api/agent/keys/opencode-go/endpoint").get_json()
    assert data["created"] and data["profile_id"] == "opencode-go"
    prof = next(p for p in data["profiles"] if p["id"] == "opencode-go")
    assert prof["api_key_source"] == "vault" and prof["label"] == "OpenCode Go"
    row = next(k for k in data["keys"] if k["id"] == "opencode-go")
    assert row["endpoint_ids"] == ["opencode-go"]
    again = client.post("/api/agent/keys/opencode-go/endpoint").get_json()
    assert again["created"] is False and again["profile_id"] == "opencode-go"
    assert "sk-ocg-secret-000" not in json.dumps(data)
    assert client.post("/api/agent/keys/nope/endpoint").status_code == 404
    login("cosci")
    assert client.post("/api/agent/keys/opencode-go/endpoint").status_code == 403


def test_chats_that_stored_an_endpoint_label_resolve_to_that_endpoint(cowork):
    """Older chats stored the provider *label* ("OpenCode Go"); they must not land on the main endpoint."""
    client, _, _ = cowork
    _profiles(client)
    _save(client, provider_label="Google Gemini")
    with app.app_context():
        db = get_db()
        settings = agent_settings.read_settings(db)
        route = routing.chat_route(db, settings, {"provider": "Cloud", "model": "cloud-big"}, {})
        assert (route.profile, route.model) == ("cloud", "cloud-big")
        route = routing.chat_route(db, settings, {"provider": "Local (Local — Keyless)", "model": "qwen3:8b"}, {})
        assert route.profile == "local"
        route = routing.chat_route(db, settings, {"provider": "Google Gemini", "model": "g"}, {})
        assert route.profile == "default"
        route = routing.chat_route(db, settings, {"provider": "Nobody", "model": "m"}, {})
        assert route.profile == "default"


def test_alias_endpoint_without_an_alias_is_refused(cowork):
    client, _, _ = cowork
    _profiles(client)
    for prof_key, model_key in (("orchestrator_profile", "orchestrator_model"), ("subagent_profile", "subagent_model"),
                                ("hindsight_profile", "hindsight_model")):
        bad = client.put("/api/agent/settings", json={prof_key: "alias", model_key: ""})
        assert bad.status_code == 400 and "Pick an alias" in bad.get_json()["message"]
    _save(client, model_aliases=[{"name": "Helios", "profile": "cloud", "model": "cloud-small"}],
          orchestrator_profile="alias", orchestrator_model="alias:helios")


@pytest.mark.parametrize("old_alias", [False, True])
def test_named_defaults_follow_manual_tiers_and_do_not_revert_to_savant(cowork, old_alias):
    client, _, _ = cowork
    _profiles(client)
    aliases = [{"name": "Helios", "profile": "local", "model": "subq-savant-1.4-free"}] if old_alias else []
    _save(client, model="gemini-4-helium", model_aliases=aliases, tier_policy="on",
          tier_helios="default|gemini-4-helium", tier_prometheus="default|gemini-4-helium",
          tier_prometheus_fallbacks=[{"profile": "default", "model": "gemini-4-hydrogen"}],
          orchestrator_profile="alias", orchestrator_model="alias:helios",
          subagent_profile="alias", subagent_model="alias:helios",
          helios_profile="alias", helios_model="alias:helios")
    config = client.get("/api/agent/config").get_json()
    assert [a["model"] for a in config["tiers"]["bindings"]] == ["gemini-4-helium"] * 2
    assert config["tiers"]["prometheus"]["fallbacks"][0]["model"] == "gemini-4-hydrogen"
    data = client.post("/api/agent/chats", json={}).get_json()
    assert data["chat"]["model"] == "alias:helios"
    pinned = client.post("/api/agent/chats", json={"provider": "local", "model": "subq-savant-1.4-free"}).get_json()
    assert pinned["chat"]["model"] == "subq-savant-1.4-free"
    reset = client.patch(f"/api/agent/chats/{pinned['chat']['id']}", json={"follow_default": True}).get_json()
    assert not reset["prefs"].get("profile")
    with app.app_context():
        db = get_db()
        settings = agent_settings.read_settings(db)
        orch = routing.chat_route(db, settings, data["chat"], data["prefs"])
        for route in [orch, routing.agent_default(db, settings, orch), routing.helios_route(db, settings, orch),
                      routing.chat_route(db, settings, reset["chat"], reset["prefs"])]:
            assert (route.profile, route.model) == ("default", "gemini-4-helium")
        assert routing.chat_route(db, dict(settings, tier_helios="cloud|new-model"),
                                  data["chat"], data["prefs"]).model == "new-model"
