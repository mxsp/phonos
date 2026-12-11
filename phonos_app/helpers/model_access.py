"""Who may run which model: the access rules behind Server Settings -> Access.

An administrator gives a *group* of accounts rules per model:

* ``access``: ``allow`` or ``block`` (no rule = the group has no opinion on that model),
* ``order``: ``first`` (preferred: listed first, marked as recommended) or ``last``.

A group can also block every model it has no rule for (``default: "block"``).

Groups come in three layers, most specific first:

1. custom groups (the admin picks the members),
2. the account's lab role (Scientist, Operator, Viewer),
3. Everyone.

The first layer with an opinion decides. Inside the custom layer, where one account can be in
several groups, an explicit block beats an explicit allow, and both beat "block the rest".
Administrators are never blocked, so nobody can lock the lab out of its own models.

Rules are stored per model *family*: the Model Library id (``boltz2``) stands for the built-in
model, its variants and a self-hosted copy, so blocking a model cannot be sidestepped by running
its other version, and a rule survives a redeploy (which registers a new custom model id).

The policy is one JSON document in ``lab_settings``. Every path that starts a job asks
:func:`denied_message` (or uses :func:`model_access_required`); pickers use :func:`filter_models`.
"""
from __future__ import annotations

import json
import logging
import uuid
from functools import wraps
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from .lab_accounts import (
    ROLE_OPERATOR,
    ROLE_SCIENTIST,
    ROLE_VIEWER,
    get_lab_setting,
    get_user_auth_state,
    set_lab_setting,
)

logger = logging.getLogger(__name__)

SETTING_KEY = "model_access_policy"
EVERYONE = "everyone"
BUILTIN_GROUPS: Tuple[Tuple[str, str], ...] = (
    (EVERYONE, "Everyone"),
    (f"role:{ROLE_SCIENTIST}", "Scientists"),
    (f"role:{ROLE_OPERATOR}", "Operators"),
    (f"role:{ROLE_VIEWER}", "Viewers"),
)
BUILTIN_IDS = frozenset(gid for gid, _ in BUILTIN_GROUPS)
ACCESS_VALUES = ("allow", "block")
ORDER_VALUES = ("first", "last")
MAX_GROUPS = 100
MAX_RULES = 2000

# Utility models whose licence entry (model_readiness) points at another family.
_OWN_FAMILY = {"msa-search": "msa-search"}


# ---------------------------------------------------------------------------
# model id -> rule key
# ---------------------------------------------------------------------------
def _builtin_families() -> Dict[str, str]:
    from .model_readiness import _builtin_to_catalog_map

    out = {k.lower(): v for k, v in _builtin_to_catalog_map().items()}
    out.update(_OWN_FAMILY)
    return out


def _catalog_ids() -> set:
    try:
        from .model_catalog import CATALOG_BY_ID

        return set(CATALOG_BY_ID)
    except Exception:  # noqa: BLE001
        return set()


class KeyResolver:
    """Maps any model id to its rule key; reads the mapping tables once."""

    def __init__(self, db):
        from .model_readiness import _load_custom_catalog_map

        self.builtin = _builtin_families()
        self.catalog = _catalog_ids()
        self.custom = _load_custom_catalog_map(db)

    def __call__(self, model_id: Any) -> str:
        from .models import canonical_model_id, parse_user_model_id

        raw = str(model_id or "").strip()
        uid = parse_user_model_id(raw)
        if uid is not None:
            return self.custom.get(uid) or f"user-model-{uid}"
        low = raw.lower()
        for candidate in (str(canonical_model_id(raw)).lower(), low, low.replace("_", "-")):
            if candidate in self.builtin:
                return self.builtin[candidate]
            if candidate in self.catalog:
                return candidate
        return low


# ---------------------------------------------------------------------------
# storage
# ---------------------------------------------------------------------------
class PolicyUnreadable(RuntimeError):
    """The stored policy is damaged. Access is refused rather than silently opened."""


def _empty_group(gid: str, name: str) -> Dict[str, Any]:
    return {"id": gid, "name": name, "description": "", "members": [], "default": "allow", "rules": {}}


def load_policy(db) -> Dict[str, Dict[str, Any]]:
    """``{group id: group}`` with the built-in groups always present, custom groups after them."""
    groups = {gid: _empty_group(gid, name) for gid, name in BUILTIN_GROUPS}
    raw = get_lab_setting(db, SETTING_KEY, "")
    if not raw:
        return groups
    try:
        stored = json.loads(raw)["groups"]
        for g in stored:
            gid = str(g["id"])
            base = groups.get(gid) or _empty_group(gid, str(g.get("name") or gid))
            groups[gid] = dict(
                base,
                description=str(g.get("description") or ""),
                members=[int(m) for m in g.get("members") or []],
                default="block" if g.get("default") == "block" else "allow",
                rules={str(k): dict(v) for k, v in (g.get("rules") or {}).items()},
            )
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        logger.error("The stored model access policy is unreadable: %s", exc)
        raise PolicyUnreadable("The model access rules on this server are damaged; ask an administrator to check "
                               "Server Settings -> Access.") from exc
    return groups


def _store(db, groups: Dict[str, Dict[str, Any]]) -> None:
    set_lab_setting(db, SETTING_KEY, json.dumps({"version": 1, "groups": list(groups.values())}))


def _clean_rules(raw: Any) -> Dict[str, Dict[str, str]]:
    if not isinstance(raw, dict):
        raise ValueError("Rules must be an object of model -> rule.")
    if len(raw) > MAX_RULES:
        raise ValueError("Too many rules.")
    out: Dict[str, Dict[str, str]] = {}
    for key, rule in raw.items():
        key = str(key or "").strip()
        if not key or len(key) > 120 or not isinstance(rule, dict):
            raise ValueError("Invalid model rule.")
        access, order = rule.get("access") or "", rule.get("order") or ""
        if access and access not in ACCESS_VALUES:
            raise ValueError(f"Unknown access value '{access}'. Use allow or block.")
        if order and order not in ORDER_VALUES:
            raise ValueError(f"Unknown order value '{order}'. Use first or last.")
        clean = {k: v for k, v in (("access", access), ("order", order)) if v}
        if clean:
            out[key] = clean
    return out


def _clean_members(db, raw: Any) -> List[int]:
    if not isinstance(raw, (list, tuple)):
        raise ValueError("Members must be a list of user ids.")
    try:
        wanted = sorted({int(m) for m in raw})
    except (TypeError, ValueError):
        raise ValueError("Members must be a list of user ids.")
    known = {int(r["id"]) for r in db.execute("SELECT id FROM users").fetchall()}
    unknown = [m for m in wanted if m not in known]
    if unknown:
        raise ValueError(f"Unknown user id: {unknown[0]}.")
    return wanted


def _clean_name(groups: Dict[str, Dict[str, Any]], raw: Any, gid: Optional[str]) -> str:
    name = " ".join(str(raw or "").split())
    if not 1 <= len(name) <= 80:
        raise ValueError("The group needs a name (up to 80 characters).")
    if any(g["name"].lower() == name.lower() and g["id"] != gid for g in groups.values()):
        raise ValueError(f"There is already a group called '{name}'.")
    return name


def create_group(db, data: Dict[str, Any]) -> Dict[str, Any]:
    groups = load_policy(db)
    if len(groups) >= MAX_GROUPS:
        raise ValueError(f"At most {MAX_GROUPS} groups.")
    gid = "g:" + uuid.uuid4().hex[:10]
    group = _empty_group(gid, _clean_name(groups, data.get("name"), None))
    groups[gid] = group
    return _apply(db, groups, gid, data)


def update_group(db, gid: str, data: Dict[str, Any]) -> Dict[str, Any]:
    """Change the given fields of one group. Built-in groups keep their name and have no member list."""
    groups = load_policy(db)
    if gid not in groups:
        raise KeyError(gid)
    if "name" in data and gid not in BUILTIN_IDS:
        groups[gid]["name"] = _clean_name(groups, data["name"], gid)
    return _apply(db, groups, gid, data)


def _apply(db, groups: Dict[str, Dict[str, Any]], gid: str, data: Dict[str, Any]) -> Dict[str, Any]:
    group = groups[gid]
    if "description" in data:
        group["description"] = str(data["description"] or "").strip()[:300]
    if "members" in data and gid not in BUILTIN_IDS:
        group["members"] = _clean_members(db, data["members"])
    if "default" in data:
        if data["default"] not in ACCESS_VALUES:
            raise ValueError("Default must be allow or block.")
        group["default"] = data["default"]
    if "rules" in data:
        group["rules"] = _clean_rules(data["rules"])
    _store(db, groups)
    return group


def delete_group(db, gid: str) -> Dict[str, Any]:
    if gid in BUILTIN_IDS:
        raise ValueError("Built-in groups cannot be deleted; clear their rules instead.")
    groups = load_policy(db)
    group = groups.pop(gid)
    _store(db, groups)
    return group


def forget_user(db, user_id: int) -> None:
    """Drop a deleted account from every custom group."""
    groups = load_policy(db)
    if any(int(user_id) in g["members"] for g in groups.values()):
        for g in groups.values():
            g["members"] = [m for m in g["members"] if m != int(user_id)]
        _store(db, groups)


# ---------------------------------------------------------------------------
# decisions
# ---------------------------------------------------------------------------
class Access:
    """One account's view of the policy. Build it once per request and ask it about many models."""

    def __init__(self, db, user_id: Optional[int]):
        self._groups = load_policy(db)
        self.active = any(g["rules"] or g["default"] == "block" for g in self._groups.values())
        self.is_admin = False
        self._layers: List[List[Dict[str, Any]]] = []
        self._key: Optional[KeyResolver] = None
        if not self.active:
            return  # no rules at all (the default): every model is open and nothing else is read
        state = get_user_auth_state(db, user_id)
        self.is_admin = bool(state.get("is_admin"))
        uid = int(user_id) if user_id else 0
        custom = [g for gid, g in self._groups.items() if gid not in BUILTIN_IDS and uid in g["members"]]
        role = self._groups.get(f"role:{state.get('system_role')}")
        self._layers = [custom, [role] if role else [], [self._groups[EVERYONE]]]
        self._key = KeyResolver(db)

    def key(self, model_id: Any) -> str:
        return self._key(model_id) if self._key else str(model_id or "")

    def explain(self, model_id: Any) -> Dict[str, Any]:
        """``{allowed, order, group, why}``; ``group`` is the name of the group that decided."""
        if not self.active:
            return {"allowed": True, "order": "", "group": "", "why": "open"}
        key = self._key(model_id)
        order = self._order(key)
        if self.is_admin:
            return {"allowed": True, "order": order, "group": "", "why": "admin"}
        for layer in self._layers:
            for value in ("block", "allow"):
                hit = next((g for g in layer if g["rules"].get(key, {}).get("access") == value), None)
                if hit:
                    return {"allowed": value == "allow", "order": order, "group": hit["name"], "why": "rule"}
            hit = next((g for g in layer if g["default"] == "block"), None)
            if hit:
                return {"allowed": False, "order": order, "group": hit["name"], "why": "default"}
        return {"allowed": True, "order": order, "group": "", "why": "open"}

    def _order(self, key: str) -> str:
        for layer in self._layers:
            for value in ORDER_VALUES:
                if any(g["rules"].get(key, {}).get("order") == value for g in layer):
                    return value
        return ""

    def allowed(self, model_id: Any) -> bool:
        return self.explain(model_id)["allowed"]

    def rank(self, model_id: Any) -> int:
        """Sort key: preferred models 0, normal 1, "last" 2."""
        return {"first": 0, "last": 2}.get(self._order(self._key(model_id)) if self.active else "", 1)


def denied_message(db, user_id: Optional[int], model_id: Any, name: str = "") -> Optional[str]:
    """Why this account may not run the model, or ``None`` when it may."""
    try:
        if Access(db, user_id).allowed(model_id):
            return None
    except PolicyUnreadable as exc:
        if get_user_auth_state(db, user_id).get("is_admin"):
            return None
        return str(exc)
    return f"{name or _display_name(model_id)} is not enabled for your account. Ask a lab administrator for access."


def _display_name(model_id: Any) -> str:
    from .models import MODEL_SHORT_NAME_LOOKUP, canonical_model_id, parse_user_model_id

    if parse_user_model_id(model_id) is not None:
        return "This custom model"
    return MODEL_SHORT_NAME_LOOKUP.get(canonical_model_id(str(model_id or "")), str(model_id or "This model"))


def filter_models(db, user_id: Optional[int], models: Iterable[Dict[str, Any]],
                  id_of: Callable[[Dict[str, Any]], Any] = lambda m: m.get("id"), *,
                  keep_blocked: bool = False) -> List[Dict[str, Any]]:
    """The models this account may run. Marks ``access_order`` on models an admin moved up or down.

    ``keep_blocked`` keeps blocked models in the list, switched off and marked ``access_blocked``,
    for views that also need their names (job history, the model overview).
    """
    models = list(models)
    try:
        access = Access(db, user_id)
    except PolicyUnreadable:
        if get_user_auth_state(db, user_id).get("is_admin"):
            return models
        return [_mark_blocked(m) for m in models] if keep_blocked else []
    if not access.active:
        return models
    out = []
    for m in models:
        verdict = access.explain(id_of(m))
        if not verdict["allowed"]:
            if keep_blocked:
                out.append(_mark_blocked(m))
            continue
        out.append(dict(m, access_order=verdict["order"]) if verdict["order"] else m)
    return out


def _mark_blocked(m: Dict[str, Any]) -> Dict[str, Any]:
    return dict(m, access_blocked=True, ready=False, is_active=False, missing_key_provider=None,
                not_ready_reason="Not enabled for your account by a lab administrator")


def order_rank(model: Dict[str, Any]) -> int:
    """Sort key for dicts that went through :func:`filter_models`."""
    return {"first": 0, "last": 2}.get(str(model.get("access_order") or ""), 1)


def custom_id(model: Dict[str, Any]) -> str:
    """``id_of`` for ``user_models`` rows, whose ``id`` is the plain number."""
    return f"user-model-{model.get('id')}"


def flow_denied_message(db, user_id: Optional[int], nodes: Iterable[Any]) -> Optional[str]:
    """The first model step of a flow this account may not run. A model node's type is the model id,
    ``user-<id>`` for a custom model, or the generic ``folding`` / ``docking``; other nodes run no model."""
    generic = {"folding": "esmfold", "docking": "diffdock"}
    known = set(_builtin_families()) | _catalog_ids()
    for node in nodes:
        if not isinstance(node, dict):
            continue
        kind = str(node.get("type") or "")
        if kind.startswith("user-") and kind[5:].isdigit():
            model_id = f"user-model-{kind[5:]}"
        else:
            model_id = generic.get(kind, kind)
            if model_id.lower() not in known:
                continue
        message = denied_message(db, user_id, model_id)
        if message:
            return message
    return None


def denied_response(db, user_id: Optional[int], model_id: Any, name: str = ""):
    """A ready 403 JSON response, or ``None``. ``error`` and ``message`` carry the same text because
    the model pages read either one."""
    message = denied_message(db, user_id, model_id, name)
    if not message:
        return None
    from flask import jsonify

    return jsonify({"status": "error", "code": "model_access_denied", "error": message, "message": message}), 403


def model_access_required(model_id: str):
    """Route decorator for pages that call one fixed model directly. Put it below ``login_required``."""

    def decorator(f):
        @wraps(f)
        def wrapper(*args, **kwargs):
            from flask import session

            from .database import get_db

            return denied_response(get_db(), session.get("user_id"), model_id) or f(*args, **kwargs)

        return wrapper

    return decorator


# ---------------------------------------------------------------------------
# the admin page's model list
# ---------------------------------------------------------------------------
def model_rows(db) -> List[Dict[str, Any]]:
    """One row per model family: ``{key, name, category, sources, installed, owner}``."""
    from config import Config

    from .model_catalog import CATALOG, CATEGORIES

    key_of = KeyResolver(db)
    hidden = set(getattr(Config, "UI_HIDDEN_MODEL_IDS", ()) or ())
    rows: Dict[str, Dict[str, Any]] = {}

    def row(key: str, name: str, category: str) -> Dict[str, Any]:
        return rows.setdefault(key, {"key": key, "name": name, "category": category, "sources": [],
                                     "installed": False, "owner": ""})

    for entry in CATALOG:
        row(entry["id"], entry["name"], CATEGORIES.get(entry.get("category"), ""))
    for m in Config.SUPPORTED_MODELS:
        if m.get("retired") or m.get("id") in hidden or not m.get("available", True):
            continue
        r = row(key_of(m["id"]), m.get("short_name") or m.get("name") or m["id"], "Built-in")
        r["installed"] = True
        if "builtin" not in r["sources"]:
            r["sources"].append("builtin")
    try:
        customs = db.execute(
            "SELECT um.id, um.model_name, um.is_active, um.is_public, u.username FROM user_models um "
            "LEFT JOIN users u ON um.user_id = u.id ORDER BY um.id").fetchall()
    except Exception:  # noqa: BLE001 - no custom models table yet
        customs = []
    for c in customs:
        key = key_of(f"user-model-{c['id']}")
        mapped = key in rows
        r = row(key, c["model_name"] or key, "Custom model")
        if not mapped:
            r["owner"] = c["username"] or ""
        if c["is_active"]:
            r["installed"] = True
        source = "selfhosted" if mapped else "custom"
        if source not in r["sources"]:
            r["sources"].append(source)
    return sorted(rows.values(), key=lambda r: (not r["installed"], r["name"].lower()))
