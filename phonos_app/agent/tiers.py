"""Two-tier model policy for Phonos Pandora: **Helios** (economy) and **Prometheus** (frontier).

The platform runs on two named tiers instead of one flat "best model everywhere" setting:

* **Helios** – cheap, fast and good enough.  It is the default for every worker: Tier-1 Team
  Leads, Tier-2 Leaf Subagents, judges and subgoal runners.
* **Prometheus** – the frontier model.  It is expensive (it "eats quota"), so its calls are
  metered through a per-turn :class:`TierBudget`.  Prometheus is used for the orchestrator's
  own planning/synthesis and for explicitly escalated hard work (a Team Lead chartered with
  ``tier="prometheus"``, or an escalation triggered after a Helios failure), never by accident.

The tiers are resolved from model aliases so an administrator can retarget either tier in one
place (``Settings → Pandora → Custom model aliases``): aliases named ``Helios`` / ``Prometheus``
(or the explicit ``tier_helios`` / ``tier_prometheus`` settings) are picked up automatically.
When no alias exists the policy degrades cleanly to the existing routing (``agent_default`` /
``team_lead_routes``) and never invents a second endpoint.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field

from . import model_aliases, routing
from . import settings as agent_settings

TIER_HELIOS = "helios"
TIER_PROMETHEUS = "prometheus"
TIERS = (TIER_HELIOS, TIER_PROMETHEUS)
DEFAULT_FRONTIER_CALLS = 2


class TierBudget:
    """Thread-safe per-turn meter for frontier (Prometheus) calls.

    One budget is shared by the orchestrator, its Team Leads and any subgoal worktrees in the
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
        """Reserve one frontier call; returns False when the turn's budget is exhausted."""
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
    candidates: list[str] = []
    if raw:
        candidates.append(raw)
    candidates += [f"alias:{tier}", tier, tier.capitalize(), tier.title()]
    for ref in candidates:
        alias = model_aliases.lookup(settings, ref)
        if alias is not None:
            return alias
    return None


def _tier_route(db, settings: dict, tier: str, *, source: str) -> routing.Route | None:
    alias = _alias_for(settings, tier)
    if alias is not None:
        ref = model_aliases.alias_ref(alias["id"])
        route = routing.route_for(db, settings, model_aliases.ALIAS_PROFILE, ref, source)
        if route.model:
            return route
    raw = str(settings.get(f"tier_{tier}") or "").strip()
    if raw and not model_aliases.is_alias_ref(raw) and not raw.lower().startswith("alias:"):
        # Explicit non-alias target: a bare model id on the main endpoint.
        route = routing.route_for(db, settings, routing.DEFAULT, raw, source)
        if route.model:
            return route
    return None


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
    if configured is None:
        # No Helios tier configured: fall back to the existing routing untouched.
        return TierPlan(False, baseline, None, TierBudget(0), "no Helios tier configured")
    economy = configured
    frontier = _tier_route(db, settings, TIER_PROMETHEUS, source="tier prometheus")
    if frontier is not None and economy.model and frontier.profile == economy.profile and frontier.model == economy.model:
        frontier = None  # both tiers point at the same target: no separate quota tier
    limit = _int_or(settings.get("tier_frontier_calls"), DEFAULT_FRONTIER_CALLS)
    if prefs.get("frontier_calls") not in (None, ""):
        limit = _int_or(prefs.get("frontier_calls"), limit)
    limit = max(0, min(20, limit))
    return TierPlan(True, economy, frontier, TierBudget(limit), "two-tier policy")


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
            "Helios is the default for all workers; Prometheus is reserved for the orchestrator "
            "and explicit escalations capped by the per-turn frontier budget."
        ),
    }
