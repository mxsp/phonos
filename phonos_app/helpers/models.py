"""Model lookup helpers (built-in models + user/custom model aliases)."""
from __future__ import annotations

import re
from typing import Any, Dict, Optional, Tuple

from config import Config

MODEL_NAME_LOOKUP = {model["id"]: model["name"] for model in Config.SUPPORTED_MODELS}
MODEL_SHORT_NAME_LOOKUP = {
    model["id"]: (model.get("short_name") or model["name"])
    for model in Config.SUPPORTED_MODELS
}

# Legacy / alternate identifiers that map onto a canonical SUPPORTED_MODELS id.
# Jobs and workers persist the numeric "type-N" ids (Boltz2 == "type-9"), while
# submissions, flows and the external bridge sometimes pass the friendly alias.
# Resolve them all so nothing user-facing ever shows a raw id like "type-9".
MODEL_ID_ALIASES = {
    "boltz2": "type-9",
    "type-boltz2": "type-9",
    # Canonical model ids now match the Model Library catalog ids.  Keep the
    # old "-re" / legacy NIM ids readable for stored jobs, old API keys and
    # endpoint overrides without presenting them as selectable models.
    "esmfold-re": "esmfold",
    "type-0": "esmfold",
    "alphafold2-re": "alphafold2",
    "alphafold2-re-multimer": "alphafold2",
    "type-2": "alphafold2",
    "diffdock-re": "diffdock",
    "type-3": "diffdock",
    "proteinmpnn-re": "proteinmpnn",
    "type-4": "proteinmpnn",
}

_USER_MODEL_PREFIX_RE = re.compile(r"^(?:user[-_]?model[-_]|custom[-_])(\d+)$", re.IGNORECASE)


def canonical_model_id(model_id: str) -> str:
    """Map a built-in model alias onto its canonical ``SUPPORTED_MODELS`` id."""
    if not model_id:
        return model_id
    return MODEL_ID_ALIASES.get(model_id, model_id)


def parse_user_model_id(model_id: Any) -> Optional[int]:
    """Extract numeric ``user_models.id`` from aliases like ``user-model-1``, ``user_model_1``, ``custom-1``."""
    if model_id is None:
        return None
    s = str(model_id).strip()
    m = _USER_MODEL_PREFIX_RE.match(s)
    if not m:
        return None
    try:
        return int(m.group(1))
    except ValueError:
        return None


def build_user_model_alias_map(db) -> Dict[str, Dict[str, Any]]:
    """Return a lookup mapping every alias of each ``user_models`` row to its canonical identity.

    Keys include ``user-model-<id>``, ``user_model_<id>``, ``custom-<id>``, ``custom_<id>``,
    the row's ``model_id`` slug (exact + lowercase), its lowercased ``model_name``, and any
    Model Library catalog key registered in ``model_custom_ids`` (e.g. ``omegafold``).
    """
    out: Dict[str, Dict[str, Any]] = {}
    if db is None:
        return out
    try:
        rows = db.execute("SELECT id, model_id, model_name FROM user_models").fetchall()
    except Exception:  # noqa: BLE001 - table may not exist in minimal unit-test schemas
        return out
    by_id: Dict[int, Dict[str, Any]] = {}
    for r in rows or []:
        if hasattr(r, "keys"):
            uid, slug, name = r["id"], r["model_id"], r["model_name"]
        else:
            uid, slug, name = r[0], r[1], r[2]
        if uid is None:
            continue
        uid_int = int(uid)
        canonical = f"user-model-{uid_int}"
        display = (str(name or "").strip() or str(slug or "").strip() or f"Custom Model #{uid_int}")
        entry = {"id": uid_int, "canonical": canonical, "name": display, "slug": str(slug or "").strip()}
        by_id[uid_int] = entry
        for alias in (canonical, f"user_model_{uid_int}", f"custom-{uid_int}", f"custom_{uid_int}"):
            out[alias] = entry
            out[alias.lower()] = entry
        if slug:
            s_slug = str(slug).strip()
            out.setdefault(s_slug, entry)
            out.setdefault(s_slug.lower(), entry)
        if name:
            s_name = str(name).strip().lower()
            out.setdefault(s_name, entry)

    # Also map Model Library catalog keys (e.g. "omegafold", "ligandmpnn") -> their user_models row.
    if by_id:
        try:
            import json
            from .lab_accounts import get_lab_setting

            raw_reg = get_lab_setting(db, "model_custom_ids")
            reg = json.loads(raw_reg) if raw_reg else {}
            if isinstance(reg, dict):
                for catalog_key, info in reg.items():
                    if not isinstance(info, dict) or info.get("id") is None:
                        continue
                    try:
                        uid_int = int(info["id"])
                    except (TypeError, ValueError):
                        continue
                    entry = by_id.get(uid_int)
                    if entry and catalog_key:
                        ck = str(catalog_key).strip()
                        out.setdefault(ck, entry)
                        out.setdefault(ck.lower(), entry)
        except Exception:  # noqa: BLE001 - settings table may not exist in minimal schemas
            pass
    return out


def resolve_user_model_id(
    db,
    model_id: Any,
    *,
    user_model_map: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Optional[int]:
    """Resolve an integer id, ``user-model-<id>``, ``user_model_<id>``, ``custom-<id>``,
    16-char ``user_models.model_id`` slug, catalog key, or ``model_name`` to numeric ``user_models.id``.
    """
    if model_id is None or isinstance(model_id, bool):
        return None
    if isinstance(model_id, int):
        return model_id if model_id > 0 else None
    raw = str(model_id).strip()
    if not raw:
        return None
    if raw.isdigit():
        val = int(raw)
        return val if val > 0 else None
    parsed = parse_user_model_id(raw)
    if parsed is not None:
        return parsed
    umap = user_model_map if user_model_map is not None else build_user_model_alias_map(db)
    hit = umap.get(raw) or umap.get(raw.lower())
    if hit:
        return int(hit["id"])
    return None


def resolve_model_identity(
    model_id: Any,
    *,
    db=None,
    user_model_map: Optional[Dict[str, Dict[str, Any]]] = None,
    short: bool = False,
) -> Tuple[str, str]:
    """Resolve any built-in or user-model identifier/alias into ``(canonical_id, display_name)``.

    Merges all aliases of a user model (``user-model-<id>``, ``user_model_<id>``, ``custom-<id>``,
    and ``user_models.model_id`` slugs) onto canonical ``user-model-<id>`` with its human-readable
    ``model_name``.
    """
    if not model_id:
        return ("unknown", "Unknown model")
    raw = str(model_id).strip()
    canonical = canonical_model_id(raw)
    if canonical in MODEL_NAME_LOOKUP:
        name = (MODEL_SHORT_NAME_LOOKUP.get(canonical) if short else None) or MODEL_NAME_LOOKUP[canonical]
        return (canonical, name)

    umap = user_model_map
    if umap is None and db is not None:
        umap = build_user_model_alias_map(db)
    if umap:
        hit = umap.get(raw) or umap.get(raw.lower())
        if not hit:
            uid = parse_user_model_id(raw)
            if uid is not None:
                hit = umap.get(f"user-model-{uid}")
        if hit:
            return (hit["canonical"], hit["name"])

    uid = parse_user_model_id(raw)
    if uid is not None:
        return (f"user-model-{uid}", f"Custom Model #{uid}")
    return (canonical, raw)


def get_supported_model_name(
    model_id: str,
    short: bool = False,
    *,
    db=None,
    user_model_map: Optional[Dict[str, Dict[str, Any]]] = None,
) -> str:
    """Return a human readable name for a model identifier (built-in or user model alias).

    ``short=True`` returns the compact ``short_name`` (e.g. "Boltz2") suited to
    chips/sidebars; otherwise the full ``name``. Known built-in and user models
    never resolve to a raw ``type-N`` or ``user-model-N`` id.
    """
    if not model_id:
        return "Unknown model"
    _canonical, name = resolve_model_identity(model_id, db=db, user_model_map=user_model_map, short=short)
    return name
