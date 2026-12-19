"""Admin allowlist of Copilot language models for non-admin users (agent/llm_access.py)."""
from __future__ import annotations

import os

os.environ.setdefault("ENABLE_COPILOT", "true")

from phonos_app.agent import llm_access, routing  # noqa: E402

ADMIN = {"id": 1, "is_admin": True}
USER = {"id": 2, "is_admin": False}


def _settings(entries=None, model="gemini-3.5-flash"):
    return {"model": model, "provider_label": "Main", "orchestrator_profile": "", "orchestrator_model": "",
            "user_models": llm_access.parse(entries or [])}


def test_parse_cleans_dedupes_and_normalises():
    raw = [{"profile": "", "model": " a "}, {"profile": "default", "model": "a"}, {"model": ""}, "x",
           {"profile": "p1", "model": "b"}]
    assert llm_access.parse(raw) == [{"profile": "default", "model": "a"}, {"profile": "p1", "model": "b"}]
    assert llm_access.parse('[{"model": "c"}]') == [{"profile": "default", "model": "c"}]
    assert llm_access.parse("not json") == []


def test_empty_list_means_no_restriction():
    s = _settings()
    assert not llm_access.restricted(s, USER)
    assert llm_access.is_allowed(None, s, USER, "p9", "anything")


def test_admin_is_never_restricted():
    s = _settings([{"profile": "default", "model": "a"}])
    assert not llm_access.restricted(s, ADMIN)
    assert llm_access.is_allowed(None, s, ADMIN, "default", "zzz")


def test_user_limited_to_list_plus_admin_default():
    s = _settings([{"profile": "p1", "model": "b"}])
    assert llm_access.is_allowed(None, s, USER, "p1", "b")
    assert not llm_access.is_allowed(None, s, USER, "default", "b")  # a model id belongs to its endpoint
    assert not llm_access.is_allowed(None, s, USER, "default", "gpt-x")
    assert llm_access.is_allowed(None, s, USER, "default", "gemini-3.5-flash")  # the default stays available
    assert llm_access.is_allowed(None, s, USER, "", "")  # "Default model"


def test_filter_models_keeps_allowed_and_unlisted_picks():
    s = _settings([{"profile": "default", "model": "a"}, {"profile": "default", "model": "gone"}])
    result = {"models": [{"id": "a"}, {"id": "b"}, {"id": "gemini-3.5-flash"}], "kind": "openai"}
    out = llm_access.filter_models(None, s, USER, None, result)
    assert [m["id"] for m in out["models"]] == ["a", "gemini-3.5-flash", "gone"]
    assert out["restricted"] is True
    assert llm_access.filter_models(None, s, ADMIN, None, result) is result


def test_filter_profiles_hides_endpoints_without_allowed_models():
    s = _settings([{"profile": "p1", "model": "b"}])
    profiles = [{"id": "default"}, {"id": "p1"}, {"id": "p2"}]
    assert [p["id"] for p in llm_access.filter_profiles(None, s, USER, profiles)] == ["default", "p1"]


def test_enforce_swaps_a_disallowed_route_for_the_default():
    s = _settings([{"profile": "default", "model": "a"}])
    ok = routing.Route("default", "a", "chat")
    assert llm_access.enforce(None, s, USER, ok) is ok
    bad = routing.Route("default", "expensive", "chat")
    swapped = llm_access.enforce(None, s, USER, bad)
    assert (swapped.profile, swapped.model) == ("default", "gemini-3.5-flash")
    assert llm_access.enforce(None, s, ADMIN, bad) is bad


def test_alias_display_admin_model_plus_alias_and_normal_user_alias_only():
    from phonos_app.agent import model_aliases

    s = {
        "model": "subq-savant-1.4-free",
        "provider_label": "OpenCode Go",
        "orchestrator_profile": "default",
        "orchestrator_model": "kimi-k3.1-pro",
        "subagent_profile": "default",
        "subagent_model": "deepseek-v4.1-flash",
        "hindsight_profile": "default",
        "hindsight_model": "deepseek-v4.1-flash",
        "show_provider": False,
        "user_models": llm_access.parse([
            {"profile": "default", "model": "deepseek-v4.1-flash"},
            {"profile": "default", "model": "subq-savant-1.4-free"},
        ]),
        "model_aliases": [
            {"id": "prometheus", "name": "Prometheus", "profile": "default", "model": "kimi-k3.1-pro", "enabled": True},
            {"id": "helios", "name": "Helios", "profile": "default", "model": "deepseek-v4.1-flash", "enabled": True},
        ],
    }

    # Reverse lookup and formatting
    assert model_aliases.find_for_target(s, "default", "kimi-k3.1-pro")["name"] == "Prometheus"
    assert model_aliases.display_name(s, "kimi-k3.1-pro", profile="default", is_admin=True, star=True) == "★ Prometheus (kimi-k3.1-pro)"
    assert model_aliases.display_name(s, "kimi-k3.1-pro", profile="default", is_admin=False, star=True) == "★ Prometheus"
    assert model_aliases.display_name(s, "alias:helios", is_admin=True, star=True) == "★ Helios (deepseek-v4.1-flash)"
    assert model_aliases.display_name(s, "alias:helios", is_admin=False, star=True) == "★ Helios"

    # Non-admin settings replace aliased raw models with alias:<id> and strip target model from model_aliases
    redacted_s = llm_access.redact_settings(s, USER)
    assert redacted_s["orchestrator_model"] == "alias:prometheus"
    assert redacted_s["subagent_model"] == "alias:helios"
    assert redacted_s["hindsight_model"] == "alias:helios"
    assert all("model" not in a and "profile" not in a for a in redacted_s["model_aliases"])

    # Admin settings keep raw models + full alias targets
    assert llm_access.redact_settings(s, ADMIN) is s

    # Non-admin /api/agent/models hides raw aliased models (they appear under Aliases only)
    models_res = {"models": [
        {"id": "kimi-k3.1-pro"}, {"id": "deepseek-v4.1-flash"}, {"id": "subq-savant-1.4-free"},
    ]}
    user_models = llm_access.filter_models(None, s, USER, None, models_res)
    assert [m["id"] for m in user_models["models"]] == ["subq-savant-1.4-free"]
    assert llm_access.filter_models(None, s, ADMIN, None, models_res) is models_res

    # Routes, chats, messages, stats, session graph, SSE events hide raw aliased models for normal users
    routes = {
        "orchestrator": {"profile": "default", "model": "kimi-k3.1-pro", "source": "orchestrator default",
                         "alias_id": "prometheus", "alias_name": "Prometheus"},
        "agents": {"default": {"profile": "default", "model": "deepseek-v4.1-flash", "source": "agent default",
                               "alias_id": "helios", "alias_name": "Helios"}},
        "judge": {"profile": "default", "model": "deepseek-v4.1-flash", "source": "judge",
                  "alias_id": "helios", "alias_name": "Helios"},
    }
    u_routes = llm_access.redact_routes(s, USER, routes)
    assert u_routes["orchestrator"]["model"] == "Prometheus"
    assert u_routes["agents"]["default"]["model"] == "Helios"
    assert u_routes["judge"]["model"] == "Helios"

    u_chat = llm_access.redact_chat(s, USER, {"id": 1, "model": "kimi-k3.1-pro", "provider": "default"})
    assert u_chat["model"] == "alias:prometheus"
    assert u_chat["provider"] == "alias"
    # Historical chats stored the human provider_label (e.g. "OpenCode Go") in chat.provider
    u_chat_legacy = llm_access.redact_chat(s, USER, {"id": 47, "model": "kimi-k3.1-pro", "provider": "OpenCode Go"})
    assert u_chat_legacy["model"] == "alias:prometheus"
    assert u_chat_legacy["provider"] == "alias"

    u_msgs = llm_access.redact_messages(s, USER, [{"id": 1, "role": "assistant", "model": "deepseek-v4.1-flash"}])
    assert u_msgs[0]["model"] == "★ Helios"
    assert llm_access.redact_messages(s, ADMIN, [{"id": 1, "role": "assistant", "model": "deepseek-v4.1-flash"}])[0]["model"] == "deepseek-v4.1-flash"

    u_stats = llm_access.redact_stats(s, USER, {"by_model": [
        {"model": "deepseek-v4.1-flash", "rounds": 2, "total_tokens": 100, "cost": 0.01},
        {"model": "alias:helios", "rounds": 1, "total_tokens": 50, "cost": 0.005},
    ]})
    assert len(u_stats["by_model"]) == 1
    assert u_stats["by_model"][0]["model"] == "★ Helios"
    assert u_stats["by_model"][0]["rounds"] == 3 and u_stats["by_model"][0]["total_tokens"] == 150

    graph = {"nodes": [{"node_key": "m1", "kind": "model", "data": {"model": "kimi-k3.1-pro"}}]}
    assert llm_access.redact_session_graph(s, USER, graph)["nodes"][0]["data"]["model"] == "★ Prometheus"
    assert llm_access.redact_session_graph(s, ADMIN, graph)["nodes"][0]["data"]["model"] == "★ Prometheus (kimi-k3.1-pro)"

    sse_ev = llm_access.redact_sse_event(s, USER, {"type": "subagent_start", "model": "deepseek-v4.1-flash", "endpoint": "OpenCode Go · deepseek-v4.1-flash"})
    assert sse_ev["model"] == "Helios" and sse_ev["endpoint"] == ""


def test_system_prompt_includes_model_alias_and_base_model():
    from phonos_app.agent import harness, subagents

    s = {
        "model": "subq-savant-1.4-free",
        "model_aliases": [
            {"id": "prometheus", "name": "Prometheus", "profile": "default", "model": "kimi-k3.1-pro", "enabled": True},
            {"id": "helios", "name": "Helios", "profile": "default", "model": "deepseek-v4.1-flash", "enabled": True},
        ],
    }
    chat = {"id": 1, "model": "alias:prometheus", "provider": "alias"}
    prompt = harness.build(
        None,
        {"id": None, "username": "max3", "is_admin": False},
        chat,
        None,
        settings=s,
        model="kimi-k3.1-pro",
        profile="default",
    )
    assert 'alias "Prometheus"' in prompt
    assert "based on `kimi-k3.1-pro`" in prompt

    # Also resolves when passed alias:<id> directly without pre-resolved model
    prompt_ref = harness.build(
        None,
        {"id": None, "username": "max3", "is_admin": False},
        chat,
        None,
        settings=s,
        model="alias:helios",
        profile="alias",
    )
    assert 'alias "Helios"' in prompt_ref
    assert "based on `deepseek-v4.1-flash`" in prompt_ref

    # Unaliased model still states what model it is based on
    prompt_plain = harness.build(
        None,
        {"id": None, "username": "max3", "is_admin": False},
        {"id": 2, "model": "subq-savant-1.4-free"},
        None,
        settings=s,
        model="subq-savant-1.4-free",
        profile="default",
    )
    assert "based on `subq-savant-1.4-free`" in prompt_plain

    # Subagent prompt includes alias + base model too
    sub_prompt = subagents._system("general", {"username": "max3"}, model="deepseek-v4.1-flash", alias_name="Helios")
    assert 'alias "Helios"' in sub_prompt and "based on `deepseek-v4.1-flash`" in sub_prompt

    # Default harness makes the model aware of its SOTA bio-AI models and up-to-1-hour runtime
    assert "AlphaGenome 2" in prompt and "Evo 2" in prompt and "Boltz-2" in prompt
    assert "up to an hour" in prompt or "up to ~1 hour" in prompt
    assert ("never resubmit a duplicate job" in prompt
            or "never resubmit a duplicate while one is queued or running" in prompt)
