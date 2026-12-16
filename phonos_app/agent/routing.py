"""Which endpoint profile and model Pandora uses for the orchestrator and for its agents.

Every role is a pair *(endpoint profile, model)*; the two halves may live on different
providers.  Nothing here touches a network or reads an API key: a :class:`Route` only
names a profile id and a model, the key is resolved later by ``settings.provider`` at
call time and stays inside the server.

**Orchestrator** (the main chat model), highest priority first:

1. the chat's own choice (composer: endpoint + model, stored as ``chat.provider`` /
   ``prefs.profile`` and ``chat.model``);
2. the administrator's orchestrator default (``orchestrator_profile`` + ``orchestrator_model``),
   which a *new* chat takes over when the composer did not pick anything, and which a chat
   without a model uses for "Default model";
3. the main endpoint and its model (``base_url`` + ``model``).

**Agents** (subagents behind ``delegate_task`` / ``delegate_parallel``), per role:

0. the chat's own pick (composer: ``prefs.sub_profile`` + ``prefs.sub_model``), for every role;
1. ``subagent_roles[role]`` – an entry replaces the default as a unit: a model alone runs on
   the default agent's endpoint, an endpoint alone uses that endpoint's fast / default model;
2. the default agent (``subagent_profile`` + ``subagent_model``);
3. the endpoint's ``fast_model``, else (same endpoint as the chat) the chat's model, else the
   endpoint's default model;
4. an empty ``subagent_profile`` follows the chat's endpoint.

If an agent's endpoint fails (no key, unreachable, overloaded, unknown model, …) before it
produced any text, that agent retries once on the orchestrator's route (``Route.call()`` of
the chat, passed as ``fallback``) and says so in its result.
"""

from __future__ import annotations

from dataclasses import dataclass

from . import model_aliases
from . import settings as agent_settings

DEFAULT = agent_settings.DEFAULT_PROFILE

# Endpoint/model pairs that rejected native tools in this process: they start in text mode.
# The key is ``<profile>@<base url>|<model>`` so two providers never share an entry.
TEXT_MODE: set[str] = set()


def text_mode_key(profile_id: str | None, base_url: str, model: str) -> str:
    return f"{profile_id or DEFAULT}@{base_url or ''}|{model}"


@dataclass(frozen=True)
class Route:
    """An endpoint profile id (``default`` = main endpoint) plus a model id."""

    profile: str = DEFAULT
    model: str = ""
    source: str = ""
    label: str = ""
    alias_id: str = ""
    alias_name: str = ""

    @property
    def profile_arg(self) -> str | None:
        """What ``settings.provider`` / ``stream_completion`` expect (None = main endpoint)."""
        return None if self.profile in ("", DEFAULT) else self.profile

    def call(self) -> dict:
        """The plain-dict form handed to the subagent runner (no secrets)."""
        out = {"profile_id": self.profile_arg, "model": self.model, "label": self.label, "source": self.source}
        if self.alias_id:
            out["alias_id"] = self.alias_id
            out["alias_name"] = self.alias_name
        return out

    def public(self) -> dict:
        out = {"profile": self.profile, "model": self.model, "label": self.label, "source": self.source}
        if self.alias_id:
            out["alias_id"] = self.alias_id
            out["alias_name"] = self.alias_name
        return out


def _norm(profile) -> str:
    text = str(profile or "").strip()
    return DEFAULT if text in ("", DEFAULT) else text


class _Endpoints:
    """Profile lookups for one resolution pass (one database read per profile)."""

    def __init__(self, db, settings: dict):
        self.db = db
        self.settings = settings
        self._profiles: dict[str, dict | None] = {}

    def profile(self, profile_id: str) -> dict | None:
        if profile_id not in self._profiles:
            self._profiles[profile_id] = agent_settings.get_profile(self.db, profile_id)
        return self._profiles[profile_id]

    def exists(self, profile_id) -> bool:
        profile_id = _norm(profile_id)
        return profile_id == DEFAULT or self.profile(profile_id) is not None

    def base_model(self, profile_id: str) -> str:
        """The endpoint's own default model (the main endpoint's, when a profile has none)."""
        main = str(self.settings.get("model") or "").strip()
        if profile_id == DEFAULT:
            return main
        return str((self.profile(profile_id) or {}).get("model") or "").strip() or main

    def fast_model(self, profile_id: str) -> str:
        if profile_id == DEFAULT:
            return ""
        return str((self.profile(profile_id) or {}).get("fast_model") or "").strip()

    def name(self, profile_id: str) -> str:
        if profile_id == DEFAULT:
            return str(self.settings.get("provider_label") or "Main endpoint")
        return str((self.profile(profile_id) or {}).get("label") or profile_id)

    def route(self, profile_id: str, model: str, source: str) -> Route:
        resolved_profile, resolved_model, alias = model_aliases.resolve(self.settings, profile_id, model)
        if alias is not None:
            pid = _norm(resolved_profile)
            if self.exists(pid):
                base_label = f"{self.name(pid)} · {resolved_model}" if resolved_model else self.name(pid)
                return Route(
                    pid,
                    resolved_model,
                    source,
                    f"{alias['name']} ({base_label})",
                    alias_id=alias["id"],
                    alias_name=alias["name"],
                )
        profile_id = _norm(profile_id)
        reverse_alias = model_aliases.find_for_target(self.settings, profile_id, model)
        if reverse_alias is not None:
            base_label = f"{self.name(profile_id)} · {model}" if model else self.name(profile_id)
            return Route(
                profile_id,
                model,
                source,
                f"{reverse_alias['name']} ({base_label})",
                alias_id=reverse_alias["id"],
                alias_name=reverse_alias["name"],
            )
        return Route(profile_id, model, source, f"{self.name(profile_id)} · {model}" if model else self.name(profile_id))


def route_for(db, settings: dict, profile_id: str, model: str, source: str) -> Route:
    """A labelled route for an explicit endpoint and model (e.g. the turn's fallback endpoint)."""
    return _Endpoints(db, settings).route(profile_id, model, source)


# ---------------------------------------------------------------------------
# orchestrator
# ---------------------------------------------------------------------------
def orchestrator_default(db, settings: dict, eps: _Endpoints | None = None) -> Route:
    """The administrator's default for chats that did not pick an endpoint/model themselves."""
    eps = eps or _Endpoints(db, settings)
    wanted = str(settings.get("orchestrator_profile") or "").strip()
    model = str(settings.get("orchestrator_model") or "").strip()
    resolved_p, resolved_m, alias = model_aliases.resolve(settings, wanted, model)
    if alias is not None and eps.exists(resolved_p):
        return eps.route(wanted, model, "orchestrator default")
    if wanted and wanted != model_aliases.ALIAS_PROFILE and not eps.exists(wanted):
        # The profile was removed: its model id means nothing elsewhere, so the whole default lapses.
        return eps.route(DEFAULT, eps.base_model(DEFAULT), "main endpoint")
    profile = _norm(wanted if wanted != model_aliases.ALIAS_PROFILE else "")
    if wanted or model:
        return eps.route(profile, model or eps.base_model(profile), "orchestrator default")
    return eps.route(DEFAULT, eps.base_model(DEFAULT), "main endpoint")


def chat_route(db, settings: dict, chat: dict, prefs: dict, eps: _Endpoints | None = None) -> Route:
    """The route a chat's turn uses: its own endpoint and model, else the orchestrator default."""
    eps = eps or _Endpoints(db, settings)
    candidate = str(prefs.get("profile") or chat.get("provider") or "").strip()
    model = str(chat.get("model") or "").strip()
    resolved_p, _resolved_m, alias = model_aliases.resolve(settings, candidate, model)
    if alias is not None and eps.exists(resolved_p):
        return eps.route(candidate, model, "chat")
    if model_aliases.is_alias_ref(model) or candidate == model_aliases.ALIAS_PROFILE:
        # Alias was removed or disabled since the chat chose it: fall back to orchestrator default.
        return orchestrator_default(db, settings, eps)
    picked = bool(candidate) and candidate != DEFAULT and eps.exists(candidate)
    profile = candidate if picked else DEFAULT
    if model:
        return eps.route(profile, model, "chat")
    default = orchestrator_default(db, settings, eps)
    if not picked:
        return default  # the chat chose neither an endpoint nor a model
    if default.source == "orchestrator default" and default.profile == profile:
        return eps.route(profile, default.model, default.source)
    return eps.route(profile, eps.base_model(profile), "endpoint default")


def new_chat_route(db, settings: dict, provider="", model="") -> Route:
    """Endpoint and model a *new* chat starts with.

    ``provider`` is what the composer picked (a profile id, ``default`` for the main endpoint, ``alias``,
    or nothing); ``model`` the model (or ``alias:<id>``) it picked.  Anything not picked comes from the
    orchestrator default.
    """
    eps = _Endpoints(db, settings)
    provider = str(provider or "").strip()
    model = str(model or "").strip()
    resolved_p, _resolved_m, alias = model_aliases.resolve(settings, provider, model)
    if alias is not None and eps.exists(resolved_p):
        return eps.route(provider, model, "composer")
    default = orchestrator_default(db, settings, eps)
    if provider and provider != model_aliases.ALIAS_PROFILE and eps.exists(provider):
        profile, explicit = _norm(provider), True
    else:
        profile, explicit = default.profile, False
    if model and not model_aliases.is_alias_ref(model):
        return eps.route(profile, model, "composer")
    if default.source == "orchestrator default" and default.profile == profile:
        return eps.route(profile, default.model, default.source)
    return eps.route(profile, eps.base_model(profile), "endpoint default" if explicit else default.source)


# ---------------------------------------------------------------------------
# agents
# ---------------------------------------------------------------------------
def agent_default(db, settings: dict, orch: Route, eps: _Endpoints | None = None) -> Route:
    """The default agent route: ``subagent_profile`` / ``subagent_model``, else the chat's."""
    eps = eps or _Endpoints(db, settings)
    wanted = str(settings.get("subagent_profile") or "").strip()
    model = str(settings.get("subagent_model") or "").strip()
    resolved_p, _resolved_m, alias = model_aliases.resolve(settings, wanted, model)
    if alias is not None and eps.exists(resolved_p):
        return eps.route(wanted, model, "agent default")
    if wanted == model_aliases.ALIAS_PROFILE or model_aliases.is_alias_ref(model):
        wanted, model = "", ""
    if wanted and not eps.exists(wanted):
        wanted = ""  # a removed profile: follow the chat instead of silently using the main endpoint
    profile = _norm(wanted) if wanted else orch.profile
    explicit = bool(wanted)
    if model:
        return eps.route(profile, model, "agent default")
    fast = eps.fast_model(profile)
    if fast:
        return eps.route(profile, fast, "agent default (fast model)" if explicit else "fast model of the chat endpoint")
    if profile == orch.profile:
        return eps.route(profile, orch.model, "agent default" if explicit else "follows the chat")
    return eps.route(profile, eps.base_model(profile), "agent default")


def agent_route(db, settings: dict, role: str, orch: Route, eps: _Endpoints | None = None,
                default: Route | None = None) -> Route:
    """The route for one agent role: its own entry in ``subagent_roles``, else the default agent."""
    eps = eps or _Endpoints(db, settings)
    default = default or agent_default(db, settings, orch, eps)
    entry = (settings.get("subagent_roles") or {}).get(role) or {}
    profile, model = str(entry.get("profile") or "").strip(), str(entry.get("model") or "").strip()
    resolved_p, _resolved_m, alias = model_aliases.resolve(settings, profile, model)
    if alias is not None and eps.exists(resolved_p):
        return eps.route(profile, model, f"role {role}")
    if profile == model_aliases.ALIAS_PROFILE or model_aliases.is_alias_ref(model):
        return default
    if profile and not eps.exists(profile):
        profile = ""  # removed since it was saved: use the default endpoint, keep an explicit model
    if not profile and not model:
        return default
    source = f"role {role}"
    if not profile:
        return eps.route(default.profile, model, source)
    profile = _norm(profile)
    if model:
        return eps.route(profile, model, source)
    if profile == default.profile:
        return eps.route(profile, default.model, source)
    return eps.route(profile, eps.fast_model(profile) or eps.base_model(profile), source)


def agent_routes(db, settings: dict, orch: Route) -> dict[str, Route]:
    """``{"default": Route, <role>: Route, …}`` for every agent role."""
    from .subagents import ROLES

    eps = _Endpoints(db, settings)
    default = agent_default(db, settings, orch, eps)
    routes = {"default": default}
    for role in ROLES:
        routes[role] = agent_route(db, settings, role, orch, eps, default)
    return routes


def team_lead_route(db, settings: dict, role: str, orch: Route, *, prefs: dict | None = None,
                    eps: _Endpoints | None = None) -> Route:
    """Resolve the model route for a Tier-1 Scientific Team Lead.

    - Checks ``subagent_roles[role]`` first if the operator pinned that lead role explicitly.
    - For ``red_team_lead``: prefers an **independent model family** (configured red_team_lead ->
      reviewer role if distinct from orchestrator -> judge route if distinct -> fallback route if
      distinct -> orchestrator) to break correlated single-model blind spots.
    - For other Team Leads (literature/modeling/analysis/genomics): defaults to the orchestrator's
      strong reasoning route (unless overridden in ``subagent_roles``), reserving fast/cheap models
      for Tier-2 leaf subagents.
    """
    eps = eps or _Endpoints(db, settings)
    role_key = str(role or "").strip().lower()
    roles_cfg = settings.get("subagent_roles") or {}
    if role_key in roles_cfg and isinstance(roles_cfg[role_key], dict):
        entry = roles_cfg[role_key]
        if str(entry.get("profile") or "").strip() or str(entry.get("model") or "").strip():
            return agent_route(db, settings, role_key, orch, eps, orch)
    if role_key == "red_team_lead":
        candidates: list[Route | None] = []
        if "reviewer" in roles_cfg:
            candidates.append(agent_route(db, settings, "reviewer", orch, eps, orch))
        candidates.append(judge_route(db, settings, orch, prefs=prefs, eps=eps))
        candidates.append(fallback_route(db, settings, orch, eps=eps))
        for cand in candidates:
            if cand is not None and cand.model and (cand.model != orch.model or cand.profile != orch.profile):
                return Route(cand.profile, cand.model, f"red-team diverse ({cand.source})",
                             cand.label, cand.alias_id, cand.alias_name)
    return Route(orch.profile, orch.model, f"team lead ({orch.source or 'chat'})",
                 orch.label, orch.alias_id, orch.alias_name)


def team_lead_routes(db, settings: dict, orch: Route, *, prefs: dict | None = None) -> dict[str, Route]:
    """``{<lead_role>: Route}`` for every Tier-1 Team Lead role."""
    from .teams import LEAD_ROLES

    eps = _Endpoints(db, settings)
    return {role: team_lead_route(db, settings, role, orch, prefs=prefs, eps=eps) for role in LEAD_ROLES}


def with_chat_agents(db, settings: dict, prefs: dict | None) -> dict:
    """``settings`` with the subagent endpoint/model this chat picked; it replaces the role models too."""
    prefs = prefs or {}
    profile = str(prefs.get("sub_profile") or "").strip()
    model = str(prefs.get("sub_model") or "").strip()
    if profile == model_aliases.ALIAS_PROFILE or model_aliases.is_alias_ref(model):
        resolved_p, _resolved_m, alias = model_aliases.resolve(settings, profile, model)
        if alias is not None and _Endpoints(db, settings).exists(resolved_p):
            return {**settings, "subagent_profile": model_aliases.ALIAS_PROFILE, "subagent_model": model, "subagent_roles": {}}
        return settings
    if not profile or not _Endpoints(db, settings).exists(profile):
        return settings  # nothing picked, or the endpoint was removed (its model id means nothing elsewhere)
    return {**settings, "subagent_profile": profile, "subagent_model": model, "subagent_roles": {}}


def judge_route(db, settings: dict, orch: Route, *, prefs: dict | None = None,
                eps: _Endpoints | None = None) -> Route | None:
    """Independent route for the backpropagation / hindsight judge (separate from orchestrator & subagents).

    Priority:
    1. Per-chat ``prefs.judge_profile`` / ``prefs.judge_model`` (``"off"`` disables for this chat);
    2. Admin ``hindsight_profile`` / ``hindsight_model`` (alias-aware);
    3. Explicit ``subagent_roles["reviewer"]`` if configured by admin;
    4. Reviewer agent fallback (never overridden by per-chat ``sub_profile`` / ``sub_model``).
    """
    prefs = prefs or {}
    chat_prof = str(prefs.get("judge_profile") or "").strip()
    chat_model = str(prefs.get("judge_model") or "").strip()
    if chat_prof.lower() == "off" or chat_model.lower() == "off":
        return None
    if str((settings or {}).get("hindsight_review") or "on") == "off" and not (chat_prof or chat_model):
        return None
    eps = eps or _Endpoints(db, settings)
    # 1. Per-chat override
    if chat_prof or chat_model:
        resolved_p, _resolved_m, alias = model_aliases.resolve(settings, chat_prof, chat_model)
        if alias is not None and eps.exists(resolved_p):
            chosen = eps.route(chat_prof, chat_model, "chat judge")
            return chosen if chosen.model else None
        if chat_prof == model_aliases.ALIAS_PROFILE or model_aliases.is_alias_ref(chat_model):
            pass  # deleted alias -> fall through to server default
        else:
            if chat_prof and not eps.exists(chat_prof):
                chat_prof = ""
            if chat_prof or chat_model:
                pid = _norm(chat_prof) if chat_prof else orch.profile
                mdl = chat_model or eps.fast_model(pid) or eps.base_model(pid)
                chosen = eps.route(pid, mdl, "chat judge")
                return chosen if chosen.model else None
    # 2. Admin dedicated backpropagation judge route
    admin_prof = str(settings.get("hindsight_profile") or "").strip()
    admin_model = str(settings.get("hindsight_model") or "").strip()
    if admin_prof or admin_model:
        resolved_p, _resolved_m, alias = model_aliases.resolve(settings, admin_prof, admin_model)
        if alias is not None and eps.exists(resolved_p):
            chosen = eps.route(admin_prof, admin_model, "hindsight reviewer")
            return chosen if chosen.model else None
        if admin_prof != model_aliases.ALIAS_PROFILE and not model_aliases.is_alias_ref(admin_model):
            if admin_prof and not eps.exists(admin_prof):
                admin_prof = ""
            if admin_prof or admin_model:
                pid = _norm(admin_prof) if admin_prof else orch.profile
                mdl = admin_model or eps.fast_model(pid) or eps.base_model(pid)
                chosen = eps.route(pid, mdl, "hindsight reviewer")
                return chosen if chosen.model else None
    # 3. Reviewer agent role / fallback
    chosen = agent_route(db, settings, "reviewer", orch)
    return chosen if chosen.model else None


def tool_extras(db, settings: dict, orch: Route) -> dict:
    """What ``delegate_task`` / ``delegate_parallel`` read from ``ToolContext.extras``."""
    routes = agent_routes(db, settings, orch)
    return {
        "sub_routes": {key: route.call() for key, route in routes.items()},
        "sub_profile": routes["default"].profile_arg,
        "sub_model": routes["default"].model,
        "sub_fallback": orch.call(),
        "tool_mode": str(settings.get("tool_mode") or "auto"),
    }


def fallback_route(db, settings: dict, primary: Route | None = None, *, eps: _Endpoints | None = None) -> Route | None:
    """Optional fallback endpoint/model (supports custom aliases) used after failed retries."""
    fb_profile = str(settings.get("fallback_profile") or "").strip()
    fb_model = str(settings.get("fallback_model") or "").strip()
    if not fb_profile and not fb_model:
        return None
    eps = eps or _Endpoints(db, settings)
    resolved_p, _resolved_m, alias = model_aliases.resolve(settings, fb_profile, fb_model)
    chosen: Route | None = None
    if alias is not None and eps.exists(resolved_p):
        chosen = eps.route(fb_profile, fb_model, "fallback")
    elif fb_profile != model_aliases.ALIAS_PROFILE and not model_aliases.is_alias_ref(fb_model):
        pid = _norm(fb_profile) if fb_profile else (primary.profile if primary is not None else DEFAULT)
        if fb_profile and not eps.exists(pid):
            return None
        mdl = fb_model or (eps.base_model(pid) if fb_profile else "")
        if mdl:
            chosen = eps.route(pid, mdl, "fallback")
    if chosen is None or not chosen.model:
        return None
    if primary is not None and chosen.profile == primary.profile and chosen.model == primary.model:
        return None
    return chosen


def helios_route(db, settings: dict, orch: Route, *, prefs: dict | None = None,
                 eps: _Endpoints | None = None) -> Route | None:
    """Dedicated route for Helios (parallel Session Visualizer & Artifact Agent).

    Priority:
    1. Per-chat ``prefs.helios_profile`` / ``prefs.helios_model`` (``"off"`` disables for this chat);
    2. Admin ``helios_profile`` / ``helios_model`` (alias-aware);
    3. Auto-discovered enabled model alias named ``Helios`` (when present);
    4. Default fast subagent route (``agent_default``).
    """
    prefs = prefs or {}
    if str(prefs.get("helios") or "").strip().lower() == "off":
        return None
    chat_prof = str(prefs.get("helios_profile") or "").strip()
    chat_model = str(prefs.get("helios_model") or "").strip()
    if chat_prof.lower() == "off" or chat_model.lower() == "off":
        return None
    eps = eps or _Endpoints(db, settings)
    # 1. Per-chat override
    if chat_prof or chat_model:
        resolved_p, _resolved_m, alias = model_aliases.resolve(settings, chat_prof, chat_model)
        if alias is not None and eps.exists(resolved_p):
            chosen = eps.route(chat_prof, chat_model, "chat helios")
            return chosen if chosen.model else None
        if chat_prof != model_aliases.ALIAS_PROFILE and not model_aliases.is_alias_ref(chat_model):
            if chat_prof and not eps.exists(chat_prof):
                chat_prof = ""
            if chat_prof or chat_model:
                pid = _norm(chat_prof) if chat_prof else orch.profile
                mdl = chat_model or eps.fast_model(pid) or eps.base_model(pid)
                chosen = eps.route(pid, mdl, "chat helios")
                return chosen if chosen.model else None
    # 2. Admin dedicated Helios route
    admin_prof = str(settings.get("helios_profile") or "").strip()
    admin_model = str(settings.get("helios_model") or "").strip()
    if admin_prof or admin_model:
        resolved_p, _resolved_m, alias = model_aliases.resolve(settings, admin_prof, admin_model)
        if alias is not None and eps.exists(resolved_p):
            chosen = eps.route(admin_prof, admin_model, "helios visualizer")
            return chosen if chosen.model else None
        if admin_prof != model_aliases.ALIAS_PROFILE and not model_aliases.is_alias_ref(admin_model):
            if admin_prof and not eps.exists(admin_prof):
                admin_prof = ""
            if admin_prof or admin_model:
                pid = _norm(admin_prof) if admin_prof else orch.profile
                mdl = admin_model or eps.fast_model(pid) or eps.base_model(pid)
                chosen = eps.route(pid, mdl, "helios visualizer")
                return chosen if chosen.model else None
    # 3. Auto-discover an enabled 'Helios' model alias when the admin defined one
    helios_alias = model_aliases.lookup(settings, "helios")
    if helios_alias is not None and eps.exists(helios_alias.get("profile") or DEFAULT):
        chosen = eps.route(model_aliases.ALIAS_PROFILE, model_aliases.alias_ref(helios_alias["id"]), "helios alias")
        if chosen.model:
            return chosen
    # 4. Fast agent default
    chosen = agent_default(db, settings, orch, eps)
    return chosen if chosen.model else None


def describe(db, settings: dict) -> dict:
    """The effective routing for the settings screen, as for a chat that picked nothing."""
    from .subagents import ROLES

    eps = _Endpoints(db, settings)
    orch = orchestrator_default(db, settings, eps)
    routes = agent_routes(db, settings, orch)
    judge = judge_route(db, settings, orch, eps=eps)
    helios = helios_route(db, settings, orch, eps=eps) if str(settings.get("helios_visualizer") or "auto") != "off" else None
    fb = fallback_route(db, settings, orch, eps=eps)
    return {
        "orchestrator": orch.public(),
        "agents": {key: route.public() for key, route in routes.items()},
        "judge": judge.public() if judge is not None else None,
        "helios": helios.public() if helios is not None else None,
        "fallback": fb.public() if fb is not None else None,
        "roles": [{"id": key, "label": value[0]} for key, value in ROLES.items()],
    }
