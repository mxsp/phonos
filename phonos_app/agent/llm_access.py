"""Which Pandora language models non-admin users may pick (Settings → Pandora → Models for users).

The administrator keeps a list of *(endpoint profile, model)* pairs in the ``user_models``
setting (JSON). An empty list means "no restriction": every model of every endpoint is
offered, as before. With a list:

* ``/api/agent/models`` and the endpoint list in ``/api/agent/config`` show a non-admin only
  the listed models and the endpoints that carry one;
* creating or changing a chat with another model is refused (403);
* at turn time a chat whose model is not (or no longer) allowed runs on the first allowed
  pair instead, so an allowlist change also applies to existing chats.

The administrator's orchestrator default (the model a new chat starts with) is always
allowed, so users are never left without a working model. Admins are never restricted.
"""
from __future__ import annotations

import json

from . import model_aliases, routing

DEFAULT = routing.DEFAULT
MAX_ENTRIES = 200


def _norm_profile(value) -> str:
    text = str(value or "").strip()
    return DEFAULT if text in ("", DEFAULT) else text[:80]


def parse(raw) -> list[dict]:
    """The stored list, cleaned: ``[{"profile": "default", "model": "gemini-3.5-flash"}, …]``."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw.strip() else []
        except ValueError:
            raw = []
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        model = str(item.get("model") or "").strip()[:160]
        if not model:
            continue
        key = (_norm_profile(item.get("profile")), model)
        if key in seen:
            continue
        seen.add(key)
        out.append({"profile": key[0], "model": key[1]})
        if len(out) >= MAX_ENTRIES:
            break
    return out


def entries(settings: dict) -> list[dict]:
    return parse(settings.get("user_models"))


def restricted(settings: dict, user: dict | None) -> bool:
    """True when this user is held to the allowlist (non-admin and the list is not empty)."""
    return not bool((user or {}).get("is_admin")) and bool(entries(settings))


def _default_pair(db, settings: dict) -> tuple[str, str]:
    route = routing.orchestrator_default(db, settings)
    return _norm_profile(route.profile), str(route.model or "").strip()


def allowed_pairs(db, settings: dict) -> set[tuple[str, str]]:
    pairs = {(e["profile"], e["model"]) for e in entries(settings)}
    profile, model = _default_pair(db, settings)
    if model:
        pairs.add((profile, model))
    return pairs


def is_allowed(db, settings: dict, user: dict | None, profile, model) -> bool:
    if not restricted(settings, user):
        return True
    model = str(model or "").strip()
    if not model:
        return True  # "Default model": resolves to the admin default, which is always allowed
    resolved_p, resolved_m, alias = model_aliases.resolve(settings, profile, model)
    allowed = allowed_pairs(db, settings)
    if alias is not None:
        if (model_aliases.ALIAS_PROFILE, alias["id"]) in allowed or (model_aliases.ALIAS_PROFILE, model_aliases.alias_ref(alias["id"])) in allowed:
            return True
        return (_norm_profile(resolved_p), resolved_m) in allowed
    return (_norm_profile(profile), model) in allowed


def allowed_profiles(db, settings: dict) -> set[str]:
    return {profile for profile, _ in allowed_pairs(db, settings)}


def models_for_profile(db, settings: dict, profile) -> set[str]:
    profile = _norm_profile(profile)
    return {model for p, model in allowed_pairs(db, settings) if p == profile}


def _aliased_models_on(settings: dict | None, profile: str) -> set[str]:
    prof = _norm_profile(profile)
    return {
        a["model"]
        for a in model_aliases.entries(settings)
        if a.get("enabled", True) and _norm_profile(a.get("profile")) == prof and a.get("model")
    }


def _alias_ref_for(settings: dict | None, profile: str | None, model: str | None) -> str:
    alias = model_aliases.find_for_target(settings, profile, model)
    return model_aliases.alias_ref(alias["id"]) if alias else str(model or "").strip()


def filter_aliases(db, settings: dict, user: dict | None, aliases: list | None = None) -> list[dict]:
    """Aliases visible to ``user``: admins get full targets; non-admins get only allowed, redacted aliases."""
    raw = model_aliases.parse(aliases if aliases is not None else (settings or {}).get("model_aliases"))
    if bool((user or {}).get("is_admin")):
        return raw
    allowed_items = [
        item for item in raw
        if item.get("enabled", True)
        and is_allowed(db, settings, user, model_aliases.ALIAS_PROFILE, model_aliases.alias_ref(item["id"]))
    ]
    return model_aliases.redact_for_user(allowed_items, hide_provider=True)


def filter_models(db, settings: dict, user: dict | None, profile, result: dict) -> dict:
    """``fetch_models_full`` output reduced to what this user may pick on ``profile``."""
    is_admin = bool((user or {}).get("is_admin"))
    if is_admin:
        return result
    aliased = _aliased_models_on(settings, profile)
    if not restricted(settings, user):
        if not aliased:
            return result
        listed = [m for m in result.get("models") or [] if isinstance(m, dict) and m.get("id") not in aliased]
        return {**result, "models": listed}
    allowed = models_for_profile(db, settings, profile)
    listed = [
        m for m in result.get("models") or []
        if isinstance(m, dict) and m.get("id") in allowed and m.get("id") not in aliased
    ]
    known = {m.get("id") for m in listed}
    # An allowed model the endpoint does not list (renamed, hidden by the provider) still shows,
    # unless it is represented by an enabled custom alias.
    listed += [{"id": model, "name": model} for model in sorted(allowed - known - aliased)]
    return {**result, "models": listed, "restricted": True}


def filter_profiles(db, settings: dict, user: dict | None, profiles: list) -> list:
    if not restricted(settings, user):
        return profiles
    keep = allowed_profiles(db, settings)
    return [p for p in profiles or [] if isinstance(p, dict) and _norm_profile(p.get("id")) in keep]


def enforce(db, settings: dict, user: dict | None, route: routing.Route) -> routing.Route:
    """The route this user's turn may use: ``route`` itself, else the first allowed pair."""
    if is_allowed(db, settings, user, route.profile, route.model):
        return route
    profile, model = _default_pair(db, settings)
    if not model:
        first = entries(settings)[0]
        profile, model = first["profile"], first["model"]
    return routing.route_for(db, settings, profile, model, "allowed for users")


# ---------------------------------------------------------------------------
# provider names for non-admins (setting ``show_provider``, off by default)
# ---------------------------------------------------------------------------
# Which service runs a model is the administrator's business: unless ``show_provider`` is on,
# a non-admin sees model ids only, never endpoint labels, base URLs or key sources.
# Aliased models always show only their alias to non-admins, and model + alias to admins.
_PROVIDER_FIELDS = ("provider_label", "base_url", "models_url", "kind", "key_provider", "key_provider_label",
                    "api_key_source", "api_key_hint", "main_key_stored", "env_locked", "keyless", "key_managed",
                    "fallback_profile", "hindsight_profile", "helios_profile", "subagent_profile", "orchestrator_profile",
                    "subagent_roles", "user_models", "harness_prompt", "system_prompt")


def hides_provider(settings: dict | None, user: dict | None) -> bool:
    return not bool((user or {}).get("is_admin")) and not bool((settings or {}).get("show_provider"))


def redact_settings(settings: dict, user: dict | None) -> dict:
    if bool((user or {}).get("is_admin")):
        return settings
    hide_prov = hides_provider(settings, user)
    out = {key: value for key, value in settings.items() if not (hide_prov and key in _PROVIDER_FIELDS)}
    for key in ("tier_helios", "tier_prometheus", "tier_helios_fallbacks", "tier_prometheus_fallbacks"):
        out.pop(key, None)
    # Replace aliased raw model settings with alias:<id> so non-admins never see underlying model IDs.
    for model_key, prof_key in (
        ("model", ""),
        ("orchestrator_model", "orchestrator_profile"),
        ("subagent_model", "subagent_profile"),
        ("hindsight_model", "hindsight_profile"),
        ("helios_model", "helios_profile"),
        ("fallback_model", "fallback_profile"),
    ):
        raw_val = settings.get(model_key)
        if raw_val:
            prof_val = settings.get(prof_key) if prof_key else DEFAULT
            alias = model_aliases.find_for_target(settings, prof_val, raw_val)
            if alias is not None:
                out[model_key] = model_aliases.alias_ref(alias["id"])
                if not hide_prov and prof_key and prof_key in out:
                    out[prof_key] = model_aliases.ALIAS_PROFILE
    if "model_aliases" in out:
        out["model_aliases"] = model_aliases.redact_for_user(out.get("model_aliases") or [], hide_provider=True)
    if hide_prov:
        out["provider_hidden"] = True
    return out


def redact_profiles(settings: dict, user: dict | None, profiles: list) -> list:
    """Endpoint ids stay (the chat stores them); labels become neutral, URLs and key details go."""
    if bool((user or {}).get("is_admin")):
        return profiles
    hide_prov = hides_provider(settings, user)
    out = []
    for index, item in enumerate(profiles or []):
        if not isinstance(item, dict):
            continue
        pid = item.get("id") or DEFAULT
        model_val = _alias_ref_for(settings, pid, item.get("model") or "")
        fast_val = _alias_ref_for(settings, pid, item.get("fast_model") or "")
        if hide_prov:
            main = bool(item.get("main")) or pid == DEFAULT
            out.append({"id": item.get("id"), "label": "Pandora models" if main else f"Model set {index + 1}",
                        "model": model_val, "fast_model": fast_val,
                        "main": main, "api_key_set": bool(item.get("api_key_set"))})
        else:
            out.append({**item, "model": model_val, "fast_model": fast_val})
    return out


def redact_routes(settings: dict, user: dict | None, routes: dict) -> dict:
    if bool((user or {}).get("is_admin")) or not isinstance(routes, dict):
        return routes
    hide_prov = hides_provider(settings, user)

    def clean(route):
        if not isinstance(route, dict):
            return route
        alias_id = route.get("alias_id") or ""
        alias_name = route.get("alias_name") or ""
        if not alias_id and route.get("model"):
            found = model_aliases.find_for_target(settings, route.get("profile"), route.get("model"))
            if found:
                alias_id = found["id"]
                alias_name = found["name"]
        if hide_prov:
            out = {"model": alias_name or route.get("model") or "", "source": route.get("source") or ""}
            if alias_id:
                out["alias_id"] = alias_id
                out["alias_name"] = alias_name
            return out
        out = dict(route)
        if route.get("fallbacks"):
            out["fallbacks"] = [clean(fb) for fb in route["fallbacks"]]
        if alias_id:
            out["model"] = alias_name
            out["alias_id"] = alias_id
            out["alias_name"] = alias_name
            out["label"] = alias_name
        return out

    return {**routes, "orchestrator": clean(routes.get("orchestrator")),
            "agents": {key: clean(value) for key, value in (routes.get("agents") or {}).items()},
            "judge": clean(routes.get("judge")),
            "helios": clean(routes.get("helios")),
            "fallback": clean(routes.get("fallback"))}


def redact_chat(settings: dict, user: dict | None, chat: dict | None, *, profile: str | None = None) -> dict | None:
    """For non-admins, replace aliased raw chat.model with ``alias:<id>`` so pickers & chips show only the alias."""
    if not isinstance(chat, dict) or bool((user or {}).get("is_admin")):
        return chat
    out = dict(chat)
    prof = profile or out.get("provider") or ""
    if out.get("model"):
        # Older chats store the human provider_label (e.g. "OpenCode Go") in chat.provider instead of "default".
        alias = None
        if prof and prof != model_aliases.ALIAS_PROFILE:
            alias = model_aliases.find_for_target(settings, prof, out["model"])
        if alias is None:
            alias = model_aliases.find_for_target(settings, None, out["model"])
        if alias is not None:
            out["model"] = model_aliases.alias_ref(alias["id"])
            out["provider"] = model_aliases.ALIAS_PROFILE
    if hides_provider(settings, user) and out.get("provider") and out.get("provider") != model_aliases.ALIAS_PROFILE:
        out["provider"] = ""
    return out


def redact_prefs(settings: dict, user: dict | None, prefs: dict | None) -> dict:
    """For non-admins, replace aliased raw sub_model / judge_model in chat prefs with ``alias:<id>``."""
    out = dict(prefs or {})
    if bool((user or {}).get("is_admin")):
        return out
    for prof_key, model_key in (("sub_profile", "sub_model"), ("judge_profile", "judge_model")):
        raw_mod = out.get(model_key)
        raw_prof = out.get(prof_key)
        if raw_mod and raw_prof != "off":
            alias = model_aliases.find_for_target(
                settings, raw_prof if raw_prof and raw_prof != model_aliases.ALIAS_PROFILE else None, raw_mod
            )
            if alias is not None:
                out[prof_key] = model_aliases.ALIAS_PROFILE
                out[model_key] = model_aliases.alias_ref(alias["id"])
    return out


def redact_messages(settings: dict, user: dict | None, messages: list | None) -> list:
    """For non-admins, replace raw model IDs on messages with their alias name only."""
    if not isinstance(messages, list):
        return messages or []
    if bool((user or {}).get("is_admin")):
        return messages
    out = []
    for msg in messages:
        if not isinstance(msg, dict) or not msg.get("model"):
            out.append(msg)
            continue
        display = model_aliases.display_name(settings, msg.get("model"), is_admin=False, star=True)
        out.append({**msg, "model": display} if display != msg.get("model") else msg)
    return out


def redact_stats(settings: dict, user: dict | None, stats_data: dict) -> dict:
    """Replace raw model IDs in ``by_model`` with alias-only labels for non-admins (merging duplicates)."""
    if not isinstance(stats_data, dict) or bool((user or {}).get("is_admin")):
        return stats_data
    by_model = stats_data.get("by_model")
    if not isinstance(by_model, list) or not by_model:
        return stats_data
    merged: dict[str, dict] = {}
    for row in by_model:
        if not isinstance(row, dict):
            continue
        label = model_aliases.display_name(settings, row.get("model"), is_admin=False, star=True) or "unknown"
        bucket = merged.get(label)
        if bucket is None:
            merged[label] = {**row, "model": label}
        else:
            for field in ("rounds", "input_tokens", "output_tokens", "total_tokens", "cache_read", "reasoning_tokens"):
                bucket[field] = int(bucket.get(field) or 0) + int(row.get(field) or 0)
            bucket["cost"] = round(float(bucket.get("cost") or 0.0) + float(row.get("cost") or 0.0), 6)
    return {
        **stats_data,
        "by_model": sorted(merged.values(), key=lambda item: item.get("total_tokens") or 0, reverse=True),
    }


def _format_graph_node(settings: dict, user: dict | None, node: dict) -> dict:
    if not isinstance(node, dict):
        return node
    data = node.get("data")
    if not isinstance(data, dict) or not data.get("model"):
        return node
    is_admin = bool((user or {}).get("is_admin"))
    display = model_aliases.display_name(settings, data.get("model"), is_admin=is_admin, star=True)
    if display == data.get("model"):
        return node
    return {**node, "data": {**data, "model": display}}


def redact_session_graph(settings: dict, user: dict | None, graph: dict | None) -> dict | None:
    if not isinstance(graph, dict):
        return graph
    nodes = graph.get("nodes")
    if not isinstance(nodes, list):
        return graph
    return {**graph, "nodes": [_format_graph_node(settings, user, n) for n in nodes]}


def redact_session_graph_node(settings: dict, user: dict | None, node: dict | None) -> dict | None:
    return _format_graph_node(settings, user, node) if isinstance(node, dict) else node


def redact_sse_event(settings: dict, user: dict | None, event: dict) -> dict:
    """Redact model/endpoint fields in live SSE events for non-admins (and format graph deltas)."""
    if not isinstance(event, dict):
        return event
    is_admin = bool((user or {}).get("is_admin"))
    etype = event.get("type")
    if etype == "graph_update" and isinstance(event.get("nodes"), list):
        return {**event, "nodes": [_format_graph_node(settings, user, n) for n in event["nodes"]]}
    if is_admin:
        return event
    hide_prov = hides_provider(settings, user)
    out = dict(event)
    if out.get("model"):
        alias = model_aliases.find_for_target(settings, None, out["model"])
        if alias is not None:
            out["model"] = alias["name"]
            out["alias_name"] = alias["name"]
    if out.get("alias_name") and etype == "hindsight":
        out["model"] = out["alias_name"]
    stats = out.get("stats")
    if isinstance(stats, dict) and isinstance(stats.get("tiers"), dict):
        plan = stats["tiers"]
        routes = redact_routes(settings, user, {"helios": plan.get("helios"), "agents": {"prometheus": plan.get("prometheus")}})
        out["stats"] = {**stats, "tiers": {**plan, "helios": routes["helios"],
                                          "prometheus": routes["agents"]["prometheus"]}}
    if hide_prov and "endpoint" in out:
        out["endpoint"] = ""
    return out
