"""Admin-defined custom model aliases for Pandora (e.g. ``Smart``, ``Fast``, ``Judge``).

An administrator can define arbitrary custom aliases mapping a friendly name/slug to an
``(endpoint profile, model)`` pair.  Aliases can be picked anywhere a model is chosen
(composer main orchestrator, subagents, backprop judge, and admin routing defaults).
When the administrator retargets an alias to a new model or endpoint, every route that
stores ``alias:<id>`` resolves to the new target automatically.
"""

from __future__ import annotations

import json
import re

ALIAS_PREFIX = "alias:"
ALIAS_PROFILE = "alias"
MAX_ALIASES = 64
_SLUG_RE = re.compile(r"[^a-z0-9._-]+")


def slugify(value: str) -> str:
    """Normalise a human alias name (e.g. ``'Smart Deep'``) to a safe slug (``'smart-deep'``)."""
    text = str(value or "").strip().lower()
    if text.startswith(ALIAS_PREFIX):
        text = text[len(ALIAS_PREFIX):].strip()
    slug = _SLUG_RE.sub("-", text).strip("-._")
    return slug[:48]


def is_alias_ref(value: str | None) -> bool:
    return str(value or "").strip().lower().startswith(ALIAS_PREFIX)


def alias_ref(alias_id: str) -> str:
    slug = slugify(alias_id)
    return f"{ALIAS_PREFIX}{slug}" if slug else ""


def parse(raw) -> list[dict]:
    """Parse and clean stored custom aliases into ``[{id, name, profile, model, description, enabled}]``."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw.strip() else []
        except ValueError:
            raw = []
    if not isinstance(raw, list):
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = " ".join(str(item.get("name") or item.get("label") or item.get("id") or "").split())[:64]
        aid = slugify(item.get("id") or name)
        model = str(item.get("model") or "").strip()[:160]
        if not aid or not name or not model:
            continue
        if is_alias_ref(model):
            continue  # disallow recursive alias chains
        if aid in seen:
            continue
        seen.add(aid)
        profile = str(item.get("profile") or "").strip()[:80] or "default"
        if profile == ALIAS_PROFILE:
            profile = "default"
        desc = " ".join(str(item.get("description") or "").split())[:200]
        enabled = item.get("enabled", True) is not False
        out.append({
            "id": aid,
            "name": name,
            "profile": profile,
            "model": model,
            "description": desc,
            "enabled": enabled,
        })
        if len(out) >= MAX_ALIASES:
            break
    return out


def entries(settings: dict | None) -> list[dict]:
    return parse((settings or {}).get("model_aliases"))


def lookup(settings_or_list, ref: str | None) -> dict | None:
    """Find an enabled alias matching ``alias:<id>``, exact slug, or exact name (case-insensitive)."""
    text = str(ref or "").strip()
    if not text:
        return None
    items = parse(settings_or_list) if isinstance(settings_or_list, (list, str)) else entries(settings_or_list)
    if not items:
        return None
    low = text.lower()
    explicit = low.startswith(ALIAS_PREFIX)
    wanted_slug = slugify(low[len(ALIAS_PREFIX):] if explicit else low)
    for item in items:
        if not item.get("enabled", True):
            continue
        if explicit and item["id"] == wanted_slug:
            return item
        if not explicit and (item["name"].lower() == low or item["id"] == low):
            return item
    return None


def find_for_target(settings_or_list, profile: str | None, model: str | None) -> dict | None:
    """Find an enabled alias for ``model`` — either direct alias ref/name or reverse lookup by target ``(profile, model)``."""
    mod = str(model or "").strip()
    if not mod:
        return None
    items = parse(settings_or_list) if isinstance(settings_or_list, (list, str)) else entries(settings_or_list)
    if not items:
        return None
    direct = lookup(items, mod)
    if direct is not None:
        return direct
    prof = str(profile or "").strip()
    if prof and prof != ALIAS_PROFILE:
        for item in items:
            if item.get("enabled", True) and item.get("profile") == prof and item.get("model") == mod:
                return item
        return None
    # Profile unspecified/unknown: prefer default profile match, else first matching enabled alias.
    fallback = None
    for item in items:
        if not item.get("enabled", True) or item.get("model") != mod:
            continue
        if item.get("profile") == "default":
            return item
        if fallback is None:
            fallback = item
    return fallback


def display_name(
    settings_or_list,
    model: str | None,
    *,
    profile: str | None = None,
    is_admin: bool = False,
    star: bool = False,
) -> str:
    """Format a model or alias for display: Admin gets ``alias (model)``, Normal user gets ``alias`` only."""
    raw = str(model or "").strip()
    if not raw:
        return ""
    alias = find_for_target(settings_or_list, profile, raw)
    if alias is None:
        return raw
    prefix = "★ " if star else ""
    if is_admin and alias.get("model"):
        return f"{prefix}{alias['name']} ({alias['model']})"
    return f"{prefix}{alias['name']}"


def resolve(settings: dict | None, profile: str | None, model: str | None) -> tuple[str, str, dict | None]:
    """Resolve ``(profile, model)`` through custom aliases.

    Returns ``(resolved_profile, resolved_model, alias_dict | None)``.
    """
    prof = str(profile or "").strip()
    mod = str(model or "").strip()
    target = None
    if prof == ALIAS_PROFILE and mod:
        target = lookup(settings, alias_ref(mod)) or lookup(settings, mod)
    elif mod:
        target = lookup(settings, mod)
    if target is None:
        return prof, mod, None
    return str(target.get("profile") or "default"), str(target.get("model") or ""), target


def redact_for_user(aliases: list[dict], *, hide_provider: bool) -> list[dict]:
    """Strip underlying endpoint/model identifiers when ``show_provider`` is off for non-admins."""
    out: list[dict] = []
    for item in parse(aliases):
        if hide_provider:
            if not item.get("enabled", True):
                continue
            out.append({
                "id": item["id"],
                "name": item["name"],
                "ref": alias_ref(item["id"]),
                "description": item.get("description") or "",
                "enabled": True,
            })
        else:
            out.append({**item, "ref": alias_ref(item["id"])})
    return out
