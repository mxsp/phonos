"""HTTP routes for model routing health and one-step provider connection.

* ``GET  /api/agent/routes/check`` – every model the platform is configured to use (orchestrator,
  default agent, pinned roles, judge, Helios visualizer, the Helios/Prometheus tiers, the global
  fallback chain and every alias with its fallbacks), each with its endpoint, key state and
  whether that endpoint actually lists the model.  It only reads model lists (no chat call, no
  cost) and never returns a key.
* ``POST /api/agent/keys/<provider>/endpoint`` – turn a stored provider key into an endpoint
  profile (from the preset), so that provider's models can be picked anywhere.

Registered on the Pandora blueprint (``router.agent_bp``): same opt-in gate, login and CSRF.
"""

from __future__ import annotations

from flask import request

from ..helpers import get_db, login_required
from ..helpers.security import csrf_protect
from . import model_aliases, routing, tiers
from . import settings as agent_settings
from .db import ensure_schema
from .router import _error, _json, _require_admin, _user, agent_bp

def _norm_id(model: str) -> str:
    text = str(model or "").strip()
    return text[len("models/"):] if text.startswith("models/") else text


def _endpoint_state(db, profile_ids: set[str], *, refresh: bool = False) -> dict[str, dict]:
    """Key state and model ids per endpoint (model lists come from the ten-minute settings cache)."""
    infos: dict[str, dict] = {}
    out: dict[str, dict] = {}
    profiles = {p["id"]: p for p in agent_settings.list_profiles(db)}
    for pid in sorted(profile_ids):
        prof = profiles.get(pid)
        if prof is None:
            out[pid] = {"id": pid, "exists": False, "label": pid, "ok": False, "error": "endpoint removed"}
            continue
        entry = {"id": pid, "exists": True, "label": prof.get("label") or pid, "base_url": prof.get("base_url") or "",
                 "key_source": prof.get("api_key_source") or "none", "ok": False, "models": None, "error": ""}
        out[pid] = entry
        try:
            info = agent_settings.provider(db, None if pid == routing.DEFAULT else pid)
        except agent_settings.SettingsError as exc:
            entry["error"] = str(exc)[:200]
            continue
        if not info.get("api_key") and not info.get("keyless"):
            entry["error"] = "no API key for this provider"
            entry["key_source"] = "none"
            continue
        infos[pid] = info

    for pid in sorted(infos):
        entry = out[pid]
        try:
            # The settings-layer cache answers repeats for ten minutes; a miss reads the list once.
            res = agent_settings.fetch_models_full(db, profile_id=None if pid == routing.DEFAULT else pid,
                                                   include_all=True, refresh=refresh)
        except agent_settings.SettingsError as exc:
            entry["error"] = str(exc)[:200] or "the model list could not be read"
            continue
        except Exception as exc:  # noqa: BLE001 - one dead endpoint must not fail the whole check
            entry["error"] = str(exc)[:200] or "the model list could not be read"
            continue
        ids = {_norm_id(m.get("id")) for m in (res.get("models") or []) if m.get("id")}
        entry["ok"] = True
        entry["models"] = len(ids)
        entry["_ids"] = ids
    return out


def _target(route: routing.Route | None, endpoints: dict[str, dict]) -> dict | None:
    if route is None or not route.model:
        return None
    pid = routing._norm(route.profile)
    ep = endpoints.get(pid) or {}
    item = {"profile": pid, "endpoint": ep.get("label") or pid, "model": route.model,
            "label": route.label, "alias_name": route.alias_name or ""}
    if not ep.get("exists", True):
        item.update(status="no_endpoint", detail="The endpoint was removed.")
    elif not ep.get("ok"):
        err = ep.get("error") or ""
        item.update(status="no_key" if "key" in err.lower() else "unreachable", detail=err)
    elif _norm_id(route.model) in (ep.get("_ids") or set()):
        item.update(status="ok", detail="")
    else:
        item.update(status="unlisted",
                    detail=f"{ep.get('label') or pid} does not list “{route.model}” ({ep.get('models')} models).")
    return item


def _check(db, settings: dict, *, refresh: bool = False) -> dict:
    eps = routing._Endpoints(db, settings)
    orch = routing.orchestrator_default(db, settings, eps)
    rows: list[tuple[str, str, routing.Route | None, list[routing.Route]]] = []
    rows.append(("orchestrator", "Orchestrator (chat default)", orch, routing.chain_for(db, settings, orch, eps=eps)))
    agent_routes = routing.agent_routes(db, settings, orch)
    default_agent = agent_routes.get("default")
    rows.append(("agent", "Default helper agent", default_agent, list(default_agent.fallbacks) if default_agent else []))
    for role, rt in agent_routes.items():
        if role != "default" and tiers.is_role_pinned(settings, role):
            rows.append((f"role:{role}", f"Agent role · {role}", rt, list(rt.fallbacks)))
    if str(settings.get("hindsight_review") or "on") != "off":
        judge = routing.judge_route(db, settings, orch, eps=eps)
        rows.append(("judge", "Backprop judge", judge, list(judge.fallbacks) if judge else []))
    if str(settings.get("helios_visualizer") or "auto") != "off":
        vis = routing.helios_route(db, settings, orch, eps=eps)
        rows.append(("helios_visualizer", "Helios visualizer", vis, list(vis.fallbacks) if vis else []))
    plan = tiers.resolve_plan(db, settings, orch)
    if plan.enabled:
        rows.append(("tier_helios", "Helios tier (economy)", plan.economy, list(plan.economy.fallbacks)))
        if plan.frontier is not None:
            rows.append(("tier_prometheus", "Prometheus tier (frontier)", plan.frontier, list(plan.frontier.fallbacks)))
    chain = routing.fallback_routes(db, settings, orch, eps=eps)
    for n, rt in enumerate(chain, start=1):
        rows.append((f"fallback:{n}", f"Fallback {n}", rt, []))
    for alias in model_aliases.entries(settings):
        if not alias.get("enabled", True):
            continue
        rt = eps.route(model_aliases.ALIAS_PROFILE, model_aliases.alias_ref(alias["id"]), "alias")
        rows.append((f"alias:{alias['id']}", f"Alias ★ {alias['name']}", rt, list(rt.fallbacks)))

    wanted: set[str] = set()
    for _id, _label, rt, extra in rows:
        for r in [rt, *extra]:
            if r is not None and r.model:
                wanted.add(routing._norm(r.profile))
    endpoints = _endpoint_state(db, wanted, refresh=refresh)
    items = []
    problems = 0
    for item_id, label, rt, extra in rows:
        primary = _target(rt, endpoints)
        chain_items = [t for t in (_target(r, endpoints) for r in extra) if t is not None]
        usable = [t for t in [primary, *chain_items] if t and t["status"] == "ok"]
        if primary is None:
            status = "unset"
        elif primary["status"] == "ok":
            status = "ok"
        elif usable:
            status = "degraded"  # the primary is broken but the chain has a working entry
        else:
            status = "broken"
        if status in ("degraded", "broken"):
            problems += 1
        items.append({"id": item_id, "role": label, "status": status, "primary": primary, "chain": chain_items})
    public_eps = {pid: {k: v for k, v in ep.items() if not k.startswith("_")} for pid, ep in endpoints.items()}
    return {"items": items, "endpoints": public_eps, "problems": problems,
            "tiers": tiers.describe(plan)}


@agent_bp.route("/api/agent/routes/check", methods=["GET"])
@login_required
def routes_check():
    db = get_db()
    user = _user(db)
    denied = _require_admin(user)
    if denied:
        return denied
    ensure_schema(db)
    settings = agent_settings.read_settings(db)
    refresh = request.args.get("refresh") in ("1", "true", "yes")
    return _json({"status": "success", **_check(db, settings, refresh=refresh)})


@agent_bp.route("/api/agent/keys/<provider_id>/endpoint", methods=["POST"])
@login_required
@csrf_protect
def key_to_endpoint(provider_id: str):
    """Create (or return) the endpoint profile for a provider whose key is stored under API keys."""
    db = get_db()
    user = _user(db)
    denied = _require_admin(user)
    if denied:
        return denied
    ensure_schema(db)
    preset = next((p for p in agent_settings.key_providers() if p["id"] == provider_id), None)
    if preset is None:
        return _error("Unknown provider.", 404)
    status = next((k for k in agent_settings.key_status(db) if k["id"] == provider_id), {})
    if not status.get("set"):
        return _error(f"Save a {preset['label']} key first.", 400)
    existing = status.get("endpoint_ids") or (status.get("endpoints") or [])
    if existing:
        return _json({"status": "success", "profile_id": existing[0], "created": False,
                      "profiles": agent_settings.list_profiles(db), "keys": agent_settings.key_status(db)})
    profile_id = preset["id"]
    n = 2
    while agent_settings.get_profile(db, profile_id) is not None:
        profile_id, n = f"{preset['id']}-{n}", n + 1
    try:
        # No key on the profile: it uses the provider key from API keys (the vault), never a copy.
        agent_settings.save_profile(db, user["id"], {
            "id": profile_id, "label": preset["label"], "base_url": preset["base_url"],
            "models_url": preset.get("models_url") or "", "model": preset.get("model") or "",
        })
    except agent_settings.SettingsError as exc:
        return _error(str(exc), 400)
    return _json({"status": "success", "profile_id": profile_id, "created": True,
                  "profiles": agent_settings.list_profiles(db), "keys": agent_settings.key_status(db)})
