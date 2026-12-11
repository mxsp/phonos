"""Which endpoint profile and model Copilot uses for the orchestrator and for its agents.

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

    @property
    def profile_arg(self) -> str | None:
        """What ``settings.provider`` / ``stream_completion`` expect (None = main endpoint)."""
        return None if self.profile in ("", DEFAULT) else self.profile

    def call(self) -> dict:
        """The plain-dict form handed to the subagent runner (no secrets)."""
        return {"profile_id": self.profile_arg, "model": self.model, "label": self.label, "source": self.source}

    def public(self) -> dict:
        return {"profile": self.profile, "model": self.model, "label": self.label, "source": self.source}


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
        profile_id = _norm(profile_id)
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
    if wanted and not eps.exists(wanted):
        # The profile was removed: its model id means nothing elsewhere, so the whole default lapses.
        return eps.route(DEFAULT, eps.base_model(DEFAULT), "main endpoint")
    profile = _norm(wanted)
    if wanted or model:
        return eps.route(profile, model or eps.base_model(profile), "orchestrator default")
    return eps.route(DEFAULT, eps.base_model(DEFAULT), "main endpoint")


def chat_route(db, settings: dict, chat: dict, prefs: dict, eps: _Endpoints | None = None) -> Route:
    """The route a chat's turn uses: its own endpoint and model, else the orchestrator default."""
    eps = eps or _Endpoints(db, settings)
    candidate = str(prefs.get("profile") or chat.get("provider") or "").strip()
    picked = bool(candidate) and candidate != DEFAULT and eps.exists(candidate)
    profile = candidate if picked else DEFAULT
    model = str(chat.get("model") or "").strip()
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

    ``provider`` is what the composer picked (a profile id, ``default`` for the main endpoint, or
    nothing); ``model`` the model it picked.  Anything not picked comes from the orchestrator default.
    """
    eps = _Endpoints(db, settings)
    provider = str(provider or "").strip()
    default = orchestrator_default(db, settings, eps)
    if provider and eps.exists(provider):
        profile, explicit = _norm(provider), True
    else:
        profile, explicit = default.profile, False
    model = str(model or "").strip()
    if model:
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


def with_chat_agents(db, settings: dict, prefs: dict | None) -> dict:
    """``settings`` with the subagent endpoint/model this chat picked; it replaces the role models too."""
    prefs = prefs or {}
    profile = str(prefs.get("sub_profile") or "").strip()
    model = str(prefs.get("sub_model") or "").strip()
    if not profile or not _Endpoints(db, settings).exists(profile):
        return settings  # nothing picked, or the endpoint was removed (its model id means nothing elsewhere)
    return {**settings, "subagent_profile": profile, "subagent_model": model, "subagent_roles": {}}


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


def describe(db, settings: dict) -> dict:
    """The effective routing for the settings screen, as for a chat that picked nothing."""
    from .subagents import ROLES

    orch = orchestrator_default(db, settings)
    routes = agent_routes(db, settings, orch)
    return {
        "orchestrator": orch.public(),
        "agents": {key: route.public() for key, route in routes.items()},
        "roles": [{"id": key, "label": value[0]} for key, value in ROLES.items()],
    }
