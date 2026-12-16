"""Per-user Pandora interface preferences (interface level and display toggles).

Pandora starts simple: only the chat.  Users who want more choose a higher
*interface level* (``simple`` → ``standard`` → ``expert``) or switch single
parts on and off.  The browser keeps a copy in localStorage for an instant first
paint; this table makes the choice follow the user to other computers.
"""

from __future__ import annotations

import json

from .db import as_dict, ensure_schema, load_json

LEVELS = ("simple", "standard", "expert")

# Display options and the values each level implies.  ``overrides`` may set any of
# them individually; unknown keys are dropped.
OPTIONS: dict[str, dict] = {
    "tool_detail": {"type": "choice", "choices": ("summary", "chips", "table"),
                    "levels": {"simple": "summary", "standard": "chips", "expert": "table"},
                    "label": "Tool calls in answers"},
    "thinking": {"type": "bool", "levels": {"simple": False, "standard": True, "expert": True},
                 "label": "Show the model's thinking"},
    "turn_stats": {"type": "bool", "levels": {"simple": False, "standard": False, "expert": True},
                   "label": "Show tokens, steps and timing after each answer"},
    "routines": {"type": "bool", "levels": {"simple": False, "standard": True, "expert": True},
                 "label": "Discovery routines on the start screen"},
    "context_bar": {"type": "bool", "levels": {"simple": False, "standard": True, "expert": True},
                    "label": "Project and page context above the chat"},
    "composer_inline": {"type": "bool", "levels": {"simple": False, "standard": False, "expert": True},
                        "label": "Model, effort and voice controls always visible (full page)"},
    "auto_open_artifacts": {"type": "bool", "levels": {"simple": True, "standard": True, "expert": True},
                            "label": "Open what Pandora shows in the side frame automatically"},
    "model_label": {"type": "bool", "levels": {"simple": False, "standard": True, "expert": True},
                    "label": "Show which model wrote each answer"},
    # Baller mode is on by default; the simple interface keeps it but hides the switch.
    "baller_switch": {"type": "bool", "levels": {"simple": False, "standard": True, "expert": True},
                      "label": "Baller switch next to the message box"},
    "hindsight": {"type": "bool", "levels": {"simple": False, "standard": True, "expert": True},
                  "label": "Show the hindsight reviewer's verdict under answers"},
}

DEFAULT = {"level": "simple", "overrides": {}}

# Sections of the right-hand sidebar on the full Pandora page.  Each is opted in (True) or
# out (False); a missing key means the default: the plan opens itself when Pandora makes
# one, the tool list stays closed until the user opens it.
RAIL_SECTIONS = ("plan", "tools")


class UiPrefsError(ValueError):
    pass


# What the user's new chats start with (chosen in the setup or the composer). Baller mode is the server's
# default for new chats (``work_mode_default``), so only the opt-outs are stored here; Superadmin is never a
# default: an administrator switches it on for one chat at a time.
CHAT_DEFAULTS = ("privilege_level", "work_mode", "sub_profile", "sub_model")


def _clean_defaults(raw) -> dict:
    from .settings import PRIVILEGE_LEVELS

    raw = raw if isinstance(raw, dict) else {}
    out = {}
    if raw.get("privilege_level") in PRIVILEGE_LEVELS:
        out["privilege_level"] = raw["privilege_level"]
    if raw.get("work_mode") in ("semi", "interactive"):
        out["work_mode"] = raw["work_mode"]
    profile = str(raw.get("sub_profile") or "").strip()[:40]
    if profile:
        out["sub_profile"] = profile
        model = str(raw.get("sub_model") or "").strip()[:160]
        if model:
            out["sub_model"] = model
    return out


def _clean_override(key: str, value):
    spec = OPTIONS.get(key)
    if spec is None or value is None:
        return None
    if spec["type"] == "bool":
        return bool(value)
    value = str(value)
    return value if value in spec["choices"] else None


def normalize(prefs: dict | None) -> dict:
    prefs = prefs if isinstance(prefs, dict) else {}
    level = str(prefs.get("level") or DEFAULT["level"])
    if level not in LEVELS:
        level = DEFAULT["level"]
    overrides = {}
    for key, value in (prefs.get("overrides") or {}).items():
        cleaned = _clean_override(str(key), value)
        if cleaned is not None:
            overrides[str(key)] = cleaned
    out = {"level": level, "overrides": overrides}
    side = prefs.get("sidebar")
    if isinstance(side, bool):
        out["sidebar"] = side
    width = prefs.get("frame_width")
    if isinstance(width, (int, float)) and 280 <= width <= 1600:
        out["frame_width"] = int(width)
    rail = prefs.get("rail")
    if isinstance(rail, dict):
        rail = {key: rail[key] for key in RAIL_SECTIONS if isinstance(rail.get(key), bool)}
        if rail:
            out["rail"] = rail
    if isinstance(prefs.get("onboarding_seen"), bool):
        out["onboarding_seen"] = prefs["onboarding_seen"]
    defaults = _clean_defaults(prefs.get("defaults"))
    if defaults:
        out["defaults"] = defaults
    return out


def effective(prefs: dict) -> dict:
    """The resolved value of every option for ``prefs``."""
    prefs = normalize(prefs)
    return {key: prefs["overrides"].get(key, spec["levels"][prefs["level"]]) for key, spec in OPTIONS.items()}


def get(db, user_id: int) -> dict:
    ensure_schema(db)
    row = as_dict(db.execute("SELECT prefs FROM phonos_agent_user_prefs WHERE user_id = %s", (user_id,)).fetchone())
    return normalize(load_json((row or {}).get("prefs"), {}) or DEFAULT)


def save(db, user_id: int, payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise UiPrefsError("Send a JSON object.")
    current = get(db, user_id)
    merged = dict(current)
    if "level" in payload:
        if payload["level"] not in LEVELS:
            raise UiPrefsError("level must be one of: " + ", ".join(LEVELS))
        merged["level"] = payload["level"]
        # Choosing a level resets the single switches unless they are sent too.
        if "overrides" not in payload:
            merged["overrides"] = {}
    if "overrides" in payload:
        if not isinstance(payload["overrides"], dict):
            raise UiPrefsError("overrides must be an object.")
        merged["overrides"] = dict(payload["overrides"]) if payload.get("replace_overrides") else \
            {**current.get("overrides", {}), **payload["overrides"]}
        merged["overrides"] = {k: v for k, v in merged["overrides"].items() if v is not None}
    for key in ("sidebar", "frame_width", "onboarding_seen"):
        if key in payload:
            merged[key] = payload[key]
    if "defaults" in payload:
        # Partial: {"defaults": {"sub_model": "x"}} keeps the rest; null or "" resets one.
        if not isinstance(payload["defaults"], dict):
            raise UiPrefsError("defaults must be an object.")
        merged["defaults"] = {**current.get("defaults", {}), **payload["defaults"]}
    if "rail" in payload:
        # One section at a time: {"rail": {"tools": true}} keeps the plan's choice; null resets one.
        if not isinstance(payload["rail"], dict):
            raise UiPrefsError("rail must be an object.")
        rail = {**current.get("rail", {}), **payload["rail"]}
        merged["rail"] = {k: v for k, v in rail.items() if v is not None}
    prefs = normalize(merged)
    text = json.dumps(prefs)
    updated = db.execute(
        "UPDATE phonos_agent_user_prefs SET prefs = %s, updated_at = CURRENT_TIMESTAMP WHERE user_id = %s",
        (text, user_id),
    )
    if not getattr(updated, "rowcount", 0):
        db.execute("INSERT INTO phonos_agent_user_prefs (user_id, prefs) VALUES (%s, %s)", (user_id, text))
    db.commit()
    return prefs


def catalog() -> dict:
    """What the browser needs to render the Interface settings."""
    return {
        "levels": list(LEVELS),
        "options": {key: {"type": spec["type"], "label": spec["label"], "levels": spec["levels"],
                          **({"choices": list(spec["choices"])} if spec["type"] == "choice" else {})}
                    for key, spec in OPTIONS.items()},
    }
