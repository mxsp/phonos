"""Two-tier model policy for Phonos Pandora: **Helios** (economy) and **Prometheus** (frontier).

Helios is the default worker route. Prometheus is available for explicitly requested
Team Lead escalations, including subgoals. Each admission reserves one slot for the
whole Lead run, which can include several model requests. The orchestrator, judge,
visualizer and explicit model pins have independent settings.

The tiers are resolved from model aliases so an administrator can retarget either tier in one
place (``Settings → Pandora → Custom model aliases``): aliases named ``Helios`` / ``Prometheus``
(or the explicit ``tier_helios`` / ``tier_prometheus`` settings) are picked up automatically.
When no alias exists the policy degrades cleanly to the existing routing (``agent_default`` /
``team_lead_routes``) and never invents a second endpoint.

Each tier may span several providers: the alias's ``fallbacks`` list (e.g. Helios = OpenCode Go
→ Gemini → local Ollama) travels with every route resolved through it, so a worker on Helios
that hits a quota or a missing model moves on to the next provider (see ``routing.chain_dicts``).
A ``tier_*`` setting may also name ``<endpoint>|<model>`` directly with its own ordered fallback list.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field, replace

from . import model_aliases, routing
from . import settings as agent_settings

TIER_HELIOS = "helios"
TIER_PROMETHEUS = "prometheus"
TIERS = (TIER_HELIOS, TIER_PROMETHEUS)
DEFAULT_FRONTIER_CALLS = 2


class TierBudget:
    """Thread-safe per-turn meter for Prometheus escalations.

    One budget is shared by all Team Leads and subgoal worktrees in the
    same turn, so parallel workers cannot collectively drain the expensive model.
    """

    def __init__(self, limit: int = DEFAULT_FRONTIER_CALLS):
        self.limit = max(0, int(limit or 0))
        self._calls: list[dict] = []
        self._blocked: list[dict] = []
        self._lock = threading.Lock()

    @property
    def used(self) -> int:
        with self._lock:
            return len(self._calls)

    @property
    def remaining(self) -> int:
        with self._lock:
            return max(0, self.limit - len(self._calls))

    def consume(self, reason: str = "", role: str = "") -> bool:
        """Reserve one escalation; returns False when the turn's budget is exhausted."""
        entry = {
            "reason": str(reason or "unspecified")[:80],
            "role": str(role or "")[:60],
            "at": round(time.time(), 1),
        }
        with self._lock:
            if len(self._calls) >= self.limit:
                self._blocked.append(entry)
                return False
            self._calls.append(entry)
            return True

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "limit": self.limit,
                "used": len(self._calls),
                "remaining": max(0, self.limit - len(self._calls)),
                "calls": list(self._calls[-8:]),
                "blocked": len(self._blocked),
            }


@dataclass
class TierPlan:
    enabled: bool
    economy: routing.Route
    frontier: routing.Route | None
    budget: TierBudget = field(default_factory=TierBudget)
    source: str = ""
    warnings: tuple = ()

    def route_for(self, tier: str | None = None) -> routing.Route:
        """The route for an explicit tier name (defaults to Helios)."""
        name = str(tier or "").strip().lower()
        if name == TIER_PROMETHEUS and self.frontier is not None:
            return self.frontier
        return self.economy

    def spend_frontier(self, reason: str = "", role: str = "") -> routing.Route | None:
        """Return the Prometheus route if the turn's frontier budget allows one more call."""
        if not self.enabled or self.frontier is None:
            return None
        if self.budget.consume(reason, role):
            return self.frontier
        return None

    def public(self) -> dict:
        return {
            "enabled": self.enabled,
            "helios": self.economy.public(),
            "prometheus": self.frontier.public() if self.frontier is not None else None,
            "frontier_budget": self.budget.snapshot(),
            "source": self.source,
            "warnings": list(self.warnings),
        }


def _int_or(value, default: int) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def _alias_for(settings: dict, tier: str) -> dict | None:
    """Find the alias configured for a tier: explicit setting first, then canonical names."""
    key = f"tier_{tier}"
    raw = str(settings.get(key) or "").strip()
    candidates = [raw] if raw else [f"alias:{tier}", tier]
    for ref in candidates:
        alias = model_aliases.lookup(settings, ref)
        if alias is not None:
            return alias
    return None


def _tier_route(db, settings: dict, tier: str, *, source: str) -> routing.Route | None:
    raw = str(settings.get(f"tier_{tier}") or "").strip()
    if raw == "@off":
        return None
    alias = _alias_for(settings, tier)
    if alias:
        ref = model_aliases.alias_ref(alias["id"])
        # An alias selected inside the tier editor always points at the shared catalogue.
        route = routing.route_for(db, {**settings, "tier_policy": "off"}, model_aliases.ALIAS_PROFILE, ref, source)
        return route if route.model and route.profile != model_aliases.ALIAS_PROFILE and route.model != ref else None
    if not raw or model_aliases.is_alias_ref(raw):
        return None
    # Concrete ids are literal even when another alias has the same name.
    profile, _, model = raw.partition("|") if "|" in raw else (routing.DEFAULT, "", raw)
    targets = [{"profile": profile, "model": model}, *model_aliases.clean_targets(settings.get(f"tier_{tier}_fallbacks"))]
    literal = {**settings, "model_aliases": []}
    routes = []
    for target in targets:
        pid = target["profile"].strip() or routing.DEFAULT
        if pid != routing.DEFAULT and not agent_settings.get_profile(db, pid):
            continue
        if target["model"].strip():
            routes.append(routing.route_for(db, literal, pid, target["model"].strip(), source))
    return replace(routes[0], fallbacks=tuple(routes[1:])) if routes else None


def resolve_plan(db, settings: dict, orch: routing.Route, *, prefs: dict | None = None) -> TierPlan:
    """Resolve the Helios/Prometheus routes and the turn's frontier-call budget."""
    prefs = prefs or {}
    enabled = str(settings.get("tier_policy") or "on").strip().lower() != "off"
    if str(prefs.get("tier_policy") or "").strip().lower() == "off":
        enabled = False
    baseline = routing.agent_default(db, settings, orch)
    if not enabled:
        return TierPlan(False, baseline, None, TierBudget(0), "tier policy off")
    configured = _tier_route(db, settings, TIER_HELIOS, source="tier helios")
    frontier = _tier_route(db, settings, TIER_PROMETHEUS, source="tier prometheus")
    if configured is None:
        # No Helios tier configured: fall back to the existing routing untouched.
        warn = ("Prometheus is set but Helios is not, so the two-tier policy is off: pick a Helios model.",) \
            if frontier is not None else ()
        if settings.get("tier_helios") and not warn:
            warn = ("Helios is disabled or unavailable. Workers use standard routing.",)
        return TierPlan(False, baseline, None, TierBudget(0), "no Helios tier configured", warn)
    economy = configured
    warnings: list[str] = []
    if frontier is not None and economy.model and frontier.profile == economy.profile and frontier.model == economy.model:
        if settings.get("tier_helios") and settings.get("tier_prometheus"):
            warnings.append("Both tiers use the same model. Each keeps its own fallback order.")
        else:
            frontier = None
            warnings.append("Helios and Prometheus point at the same model, so there is no separate frontier tier.")
    elif frontier is None:
        warnings.append("No Prometheus model: escalations stay on Helios.")
    limit = _int_or(settings.get("tier_frontier_calls"), DEFAULT_FRONTIER_CALLS)
    if prefs.get("frontier_calls") not in (None, ""):
        limit = min(limit, _int_or(prefs.get("frontier_calls"), limit))
    limit = max(0, min(20, limit))
    if frontier is not None:
        safe = tuple(fb for fb in economy.fallbacks if (fb.profile, fb.model) != (frontier.profile, frontier.model))
        if len(safe) != len(economy.fallbacks):
            warnings.append("Skipped the Prometheus primary in the Helios fallback list to avoid unmetered escalation.")
            economy = replace(economy, fallbacks=safe)
    if frontier is not None and limit == 0:
        warnings.append("The escalation limit is zero. Requested escalations stay on Helios.")
    return TierPlan(True, economy, frontier, TierBudget(limit), "two-tier policy", tuple(warnings))


def is_role_pinned(settings: dict, role: str) -> bool:
    """True when the administrator explicitly pinned this agent/lead role to a model."""
    roles = settings.get("subagent_roles") or {}
    if not isinstance(roles, dict):
        return False
    entry = roles.get(str(role or "").strip().lower()) or {}
    if not isinstance(entry, dict):
        return False
    return bool(str(entry.get("profile") or "").strip() or str(entry.get("model") or "").strip())


def subagent_routes(db, settings: dict, orch: routing.Route, plan: TierPlan, *,
                    prefs: dict | None = None) -> dict[str, routing.Route]:
    """Role routes for Tier-2 subagents: Helios everywhere unless the admin pinned a role."""
    routes = routing.agent_routes(db, settings, orch)
    if not plan.enabled or not plan.economy.model:
        return routes
    routes["default"] = plan.economy
    for role in list(routes):
        if role == "default":
            continue
        if not is_role_pinned(settings, role):
            routes[role] = plan.economy
    return routes


def lead_routes(db, settings: dict, orch: routing.Route, plan: TierPlan, *,
                prefs: dict | None = None) -> dict[str, routing.Route]:
    """Role routes for Tier-1 Team Leads: Helios everywhere unless the admin pinned a role."""
    routes = routing.team_lead_routes(db, settings, orch, prefs=prefs)
    if not plan.enabled or not plan.economy.model:
        return routes
    for role in list(routes):
        if not is_role_pinned(settings, role):
            routes[role] = plan.economy
    return routes


def describe(plan: TierPlan) -> dict:
    """JSON-safe description of the effective tier policy (used by the API and turn stats)."""
    return {
        **plan.public(),
        "policy": (
            "Helios is the worker default. Prometheus is available for explicit Team Lead "
            "escalations. Chat models and pinned routes are selected independently."
        ),
    }
