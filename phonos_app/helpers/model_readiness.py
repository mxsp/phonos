"""Live readiness, missing-key detection, and license metadata for models.

Used by ``/api/available_models``, ``/api/user-models``, and ``/api/models/readiness-summary``
so the Submit Job UI only displays models that can actually run right now, warns once when
provider API keys are missing, and exposes a unified Model Overview & Legal Note.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

_STOPPED_DEPLOY_STATES = {"stopped", "missing", "failed", "exited", "dead", "removing"}

# Fallback mapping for built-in IDs that aren't explicitly listed in catalog builtin_ids
_FALLBACK_CATALOG_IDS: Dict[str, str] = {
    "type-0": "esmfold",
    "esmfold": "esmfold",
    "esmfold-re": "esmfold",
    "type-2": "alphafold2",
    "alphafold2": "alphafold2",
    "alphafold2-re": "alphafold2",
    "alphafold2-re-multimer": "alphafold2",
    "type-3": "diffdock",
    "diffdock": "diffdock",
    "diffdock-re": "diffdock",
    "type-4": "proteinmpnn",
    "proteinmpnn": "proteinmpnn",
    "proteinmpnn-re": "proteinmpnn",
    "chai1": "chai1",
    "type-8": "evo2",
    "evo2": "evo2",
    "type-9": "boltz2",
    "boltz2-enhanced": "boltz2",
    "type-12": "rfdiffusion",
    "openfold3": "openfold3",
    "molmim": "molmim",
    "genmol": "genmol",
    "msa-search": "alphafold2",
    "cellgemma": "cellgemma",
    "alphagenome": "alphagenome",
}


def _builtin_to_catalog_map() -> Dict[str, str]:
    mapping = dict(_FALLBACK_CATALOG_IDS)
    try:
        from .model_catalog import CATALOG

        for entry in CATALOG:
            cid = str(entry.get("id") or "").strip()
            if not cid:
                continue
            for bid in entry.get("builtin_ids") or []:
                mapping[str(bid)] = cid
    except Exception:  # noqa: BLE001
        pass
    return mapping


def _license_fields_for(catalog_id: Optional[str]) -> Dict[str, Any]:
    if not catalog_id:
        return {}
    try:
        from . import model_licenses as ml

        info = ml.INFO.get(catalog_id)
        if not info:
            return {}
        summary = ml._summary(info) if hasattr(ml, "_summary") else (
            f"Code: {info.get('license_code', 'unknown')} / Weights: {info.get('license_weights', 'unknown')}"
        )
        return {
            "catalog_id": catalog_id,
            "license_summary": summary,
            "license_code": info.get("license_code") or "",
            "license_weights": info.get("license_weights") or "",
            "commercial_use": info.get("commercial_use") or "unknown",
            "terms_url": info.get("terms_url") or "",
            "citation": info.get("citation") or "",
            "license_notes": info.get("notes") or "",
            "license_links": dict(info.get("links") or {}),
            "requires_acceptance": bool(info.get("requires_acceptance")),
            "license_verify": bool(info.get("license_verify")),
            "license_copyleft": bool(info.get("license_copyleft")),
        }
    except Exception:  # noqa: BLE001
        return {}


def _resolve_provider_keys(db, user_id: Optional[int] = None) -> Dict[str, bool]:
    keys = {"nvidia-nim": False, "alphagenome": False, "huggingface": False}
    try:
        from .model_providers import (
            resolve_alphagenome_api_key,
            resolve_nvidia_api_key,
            resolve_provider_credentials,
        )

        keys["nvidia-nim"] = bool(resolve_nvidia_api_key(user_id=user_id, db=db))
        keys["alphagenome"] = bool(resolve_alphagenome_api_key(user_id=user_id, db=db))
        hf_creds = resolve_provider_credentials("huggingface", user_id=user_id, db=db)
        keys["huggingface"] = bool((hf_creds or {}).get("api_key"))
    except Exception as exc:  # noqa: BLE001
        logger.debug("Provider key resolution fallback: %s", exc)
        import os

        keys["nvidia-nim"] = bool(os.environ.get("NVIDIA_API_KEY"))
        keys["alphagenome"] = bool(os.environ.get("ALPHAGENOME_API_KEY"))
        keys["huggingface"] = bool(os.environ.get("HF_TOKEN") or os.environ.get("HUGGINGFACE_API_KEY"))
    return keys


def _load_deployments_safe(db) -> Dict[str, Dict[str, Any]]:
    if db is None:
        return {}
    try:
        from .model_deploy import list_deployments

        return list_deployments(db) or {}
    except Exception:  # noqa: BLE001
        return {}


def _load_custom_catalog_map(db) -> Dict[int, str]:
    """Map ``user_models.id`` -> Model Library catalog key (if managed by Model Library)."""
    if db is None:
        return {}
    out: Dict[int, str] = {}
    try:
        from .lab_accounts import get_lab_setting

        raw = get_lab_setting(db, "model_custom_ids")
        reg = json.loads(raw) if raw else {}
        if isinstance(reg, dict):
            for catalog_key, info in reg.items():
                if isinstance(info, dict) and info.get("id") is not None:
                    try:
                        out[int(info["id"])] = str(catalog_key).strip()
                    except (TypeError, ValueError):
                        continue
    except Exception:  # noqa: BLE001
        pass
    return out


def annotate_models_readiness(
    models: List[Dict[str, Any]],
    db=None,
    user_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Annotate built-in model dicts in place with ``ready``, ``not_ready_reason``,
    ``missing_key_provider``, and license metadata.
    """
    from .model_location import _endpoint_overrides, _host_kind, has_configured_endpoint, resolve_endpoint

    keys = _resolve_provider_keys(db, user_id=user_id)
    deployments = _load_deployments_safe(db)
    cat_map = _builtin_to_catalog_map()
    overrides, nim_base = _endpoint_overrides()
    try:
        from .model_deploy import deployment_for_builtin, deployment_running
    except Exception:  # pragma: no cover - Model Library helpers always import in the app
        deployment_for_builtin = None
        deployment_running = lambda _dep: False

    try:
        from .inprocess_runner import RUNNERS, enabled as inprocess_enabled

        inproc_on = inprocess_enabled()
        inproc_runners = RUNNERS
    except Exception:  # noqa: BLE001
        inproc_on = False
        inproc_runners = {}

    for m in models:
        mid = str(m.get("id") or "")
        cat_id = cat_map.get(mid)
        if cat_id:
            lic = _license_fields_for(cat_id)
            if lic:
                m.update(lic)

        ready = True
        reason = ""
        missing_provider: Optional[str] = None

        ui_state = str(m.get("ui_state") or "active")
        runtime_status = str(m.get("runtime_status") or "").lower()
        workers = int(m.get("worker_count") or 0)
        runs_on = m.get("runs_on") if isinstance(m.get("runs_on"), dict) else {}
        loc_kind = str(runs_on.get("kind") or "")
        dep_info = deployment_for_builtin(db, mid) if deployment_for_builtin else None
        dep_live = bool(deployment_running(dep_info))
        endpoint_configured = bool(has_configured_endpoint(mid, overrides, nim_base))

        if m.get("retired") or ui_state == "retired":
            ready = False
            reason = m.get("offline_reason") or "Model has been retired"
        elif m.get("greyed_out") or m.get("is_active") is False or m.get("available") is False or ui_state != "active":
            ready = False
            reason = m.get("offline_reason") or "Model is currently disabled or offline"
        elif runtime_status == "nim_down" or m.get("nim_available") is False:
            ready = False
            reason = m.get("offline_reason") or "Upstream model service is currently unavailable"
        else:
            # Check execution capability (worker vs in-process runner)
            can_inproc = inproc_on and (mid in inproc_runners)
            if workers <= 0:
                if m.get("runtime_managed"):
                    if not (dep_live or endpoint_configured):
                        ready = False
                        reason = "No live worker is online for this model"
                elif not can_inproc:
                    ready = False
                    reason = "No live worker is online and server in-process execution is unavailable"

        if ready and workers <= 0 and loc_kind in ("local-container", "lan", "self-hosted"):
            # A self-hosted card is only runnable with a live deployment or an explicit URL.
            if not (dep_live or endpoint_configured):
                ready = False
                reason = m.get("offline_reason") or (
                    "No running deployment or configured endpoint for this self-hosted model"
                )

        if ready:
            # Determine endpoint host kind to check required cloud API keys or stopped local containers
            res = resolve_endpoint(mid, overrides, nim_base)
            host_kind = _host_kind(res["url"]) if res and res.get("url") else ""

            if workers <= 0:
                # Cloud API key requirements
                if host_kind == "nvidia" or (loc_kind == "cloud" and not host_kind and "nvidia" in str(runs_on.get("label") or "").lower()):
                    if not keys.get("nvidia-nim"):
                        ready = False
                        missing_provider = "nvidia-nim"
                        reason = "NVIDIA API key (NVIDIA_API_KEY) is not configured"
                elif host_kind == "google" or (mid == "alphagenome" and loc_kind == "cloud"):
                    if not keys.get("alphagenome"):
                        ready = False
                        missing_provider = "alphagenome"
                        reason = "Google DeepMind AlphaGenome API key (ALPHAGENOME_API_KEY) is not configured"
                elif loc_kind == "local-container" and cat_id and cat_id in deployments:
                    dep_status = str((deployments[cat_id] or {}).get("status") or "").lower()
                    if dep_status in _STOPPED_DEPLOY_STATES:
                        ready = False
                        reason = f"Local container is {dep_status}"

        m["ready"] = ready
        m["not_ready_reason"] = reason
        m["missing_key_provider"] = missing_provider

        # Enumerate all currently ready execution backends/workers for this model
        # so the Submit Job UI lets the user choose when multiple backends exist
        # (e.g. Self-Hosted Boltz2 container AND NVIDIA NIM Cloud Boltz2, or live MRS workers).
        backends: List[Dict[str, str]] = []
        if workers > 0:
            backends.append({
                "id": "local_worker",
                "label": f"Local GPU Worker ({workers} online)",
                "kind": "local-worker",
            })
        res_ep = resolve_endpoint(mid, overrides, nim_base)
        ep_url = (res_ep or {}).get("url") or ""
        ep_host_kind = _host_kind(ep_url) if ep_url else ""
        has_self_hosted = (
            (dep_live or endpoint_configured)
            and (
                ep_host_kind in ("local", "lan", "tunnel", "ssh", "fyrefly", "remote")
                or loc_kind in ("local-container", "lan", "self-hosted")
            )
        )
        if has_self_hosted:
            sh_label = str(runs_on.get("label") or "").strip() or "Local container"
            if not sh_label.lower().startswith("self-hosted"):
                sh_label = f"Self-Hosted ({sh_label})"
            backends.append({
                "id": "self_hosted",
                "label": sh_label,
                "kind": loc_kind or "local-container",
            })

        try:
            from .worker_runtime import NIM_ENDPOINT_MAP
            is_nim_model = (mid in NIM_ENDPOINT_MAP) or (cat_id in NIM_ENDPOINT_MAP)
        except Exception:  # noqa: BLE001
            is_nim_model = ep_host_kind == "nvidia"
        if is_nim_model and keys.get("nvidia-nim"):
            backends.append({
                "id": "nvidia_nim",
                "label": "NVIDIA NIM (Cloud)",
                "kind": "cloud",
            })
        elif ep_host_kind == "google" and keys.get("alphagenome"):
            backends.append({
                "id": "google_cloud",
                "label": "Google DeepMind API (Cloud)",
                "kind": "cloud",
            })

        m["execution_backends"] = backends
        m["default_backend"] = backends[0]["id"] if backends else "auto"

    return models


def annotate_user_models_readiness(
    user_models: List[Dict[str, Any]],
    db=None,
) -> List[Dict[str, Any]]:
    """Annotate user/custom model dicts in place with ``ready``, ``not_ready_reason``, and license info."""
    deployments = _load_deployments_safe(db)
    custom_cat_map = _load_custom_catalog_map(db)
    try:
        from .model_deploy import deployment_running
    except Exception:  # pragma: no cover
        deployment_running = lambda _dep: False

    for um in user_models:
        if not isinstance(um, dict):
            continue
        uid = um.get("id")
        cat_id = custom_cat_map.get(int(uid)) if uid is not None else None
        if cat_id:
            lic = _license_fields_for(cat_id)
            if lic:
                um.update(lic)

        ready = True
        reason = ""
        if um.get("is_active") is False:
            ready = False
            reason = "Custom model is disabled"
        elif cat_id and cat_id in deployments:
            dep = deployments.get(cat_id)
            if not deployment_running(dep):
                dep_status = str((dep or {}).get("status") or "missing").lower()
                ready = False
                reason = f"Self-hosted container is {dep_status}"
        elif str(um.get("endpoint_mode") or "direct_http").lower() == "direct_http" and not str(um.get("worker_endpoint_url") or "").strip():
            ready = False
            reason = "No endpoint URL configured"

        um["ready"] = ready
        um["not_ready_reason"] = reason
        um["missing_key_provider"] = None

    return user_models


def build_readiness_summary(
    builtin_models: List[Dict[str, Any]],
    user_models: List[Dict[str, Any]],
    db=None,
    user_id: Optional[int] = None,
    is_admin: bool = False,
) -> Dict[str, Any]:
    """Build the payload for ``GET /api/models/readiness-summary``."""
    from .model_providers import PRESET_BY_ID

    try:
        from .model_licenses import TERMS_VERSION
    except Exception:  # noqa: BLE001
        TERMS_VERSION = "2026-12.2"

    keys = _resolve_provider_keys(db, user_id=user_id)

    # Group blocked models by missing key provider
    blocked_by_provider: Dict[str, List[str]] = {}
    overview: List[Dict[str, Any]] = []

    for m in builtin_models:
        if m.get("alias_of"):
            continue
        name = m.get("short_name") or m.get("name") or m.get("id")
        prov = m.get("missing_key_provider")
        if prov and not m.get("ready"):
            blocked_by_provider.setdefault(prov, []).append(str(name))
        overview.append({
            "id": m.get("id"),
            "name": name,
            "full_name": m.get("name") or name,
            "task": m.get("task") or "",
            "source": "builtin",
            "ready": bool(m.get("ready")),
            "not_ready_reason": m.get("not_ready_reason") or "",
            "missing_key_provider": prov,
            "runs_on": m.get("runs_on"),
            "license_summary": m.get("license_summary") or "",
            "license_code": m.get("license_code") or "",
            "license_weights": m.get("license_weights") or "",
            "commercial_use": m.get("commercial_use") or "unknown",
            "terms_url": m.get("terms_url") or "",
            "citation": m.get("citation") or "",
            "license_notes": m.get("license_notes") or "",
            "license_links": m.get("license_links") or {},
            "requires_acceptance": bool(m.get("requires_acceptance")),
            "license_verify": bool(m.get("license_verify")),
        })

    for um in user_models:
        name = um.get("model_name") or f"Custom #{um.get('id')}"
        overview.append({
            "id": f"user-model-{um.get('id')}",
            "name": name,
            "full_name": name,
            "task": um.get("model_type") or "custom",
            "source": "custom",
            "ready": bool(um.get("ready", um.get("is_active", True))),
            "not_ready_reason": um.get("not_ready_reason") or "",
            "missing_key_provider": None,
            "runs_on": um.get("runs_on"),
            "license_summary": um.get("license_summary") or "Custom / self-hosted endpoint",
            "license_code": um.get("license_code") or "",
            "license_weights": um.get("license_weights") or "",
            "commercial_use": um.get("commercial_use") or "unknown",
            "terms_url": um.get("terms_url") or "",
            "citation": um.get("citation") or "",
            "license_notes": um.get("license_notes") or "",
            "license_links": um.get("license_links") or {},
            "requires_acceptance": bool(um.get("requires_acceptance")),
            "license_verify": bool(um.get("license_verify")),
        })

    # Sort overview: ready first, then missing-key, then other not-ready
    overview.sort(key=lambda r: (0 if r["ready"] else (1 if r["missing_key_provider"] else 2), r["name"].lower()))

    missing_keys: List[Dict[str, Any]] = []
    for prov_id in ("nvidia-nim", "alphagenome"):
        blocked = blocked_by_provider.get(prov_id) or []
        if blocked or not keys.get(prov_id):
            preset = PRESET_BY_ID.get(prov_id, {})
            # Only report as blocking if at least one model actually needs this key
            if blocked:
                missing_keys.append({
                    "provider_id": prov_id,
                    "label": preset.get("label") or prov_id,
                    "env_var": preset.get("env_var") or "",
                    "key_url": preset.get("key_url") or "",
                    "docs_url": preset.get("docs_url") or "",
                    "terms_url": preset.get("terms_url") or "",
                    "description": preset.get("description") or "",
                    "blocked_models": blocked,
                    "blocked_count": len(blocked),
                    "optional": False,
                    "settings_url": "/admin/settings#keys" if is_admin else "/profile/settings",
                })

    ready_count = sum(1 for r in overview if r["ready"])
    total_count = len(overview)

    return {
        "ready_count": ready_count,
        "total_count": total_count,
        "hidden_not_ready_count": total_count - ready_count,
        "is_admin": is_admin,
        "keys_configured": keys,
        "missing_keys": missing_keys,
        "models_overview": overview,
        "legal_notice": {
            "terms_version": TERMS_VERSION,
            "summary": (
                "Phonos is a launcher for third-party bio-AI models and ships no model weights. "
                "Upstream code and weights licenses, citation duties, non-commercial restrictions "
                "(e.g. AlphaGenome, AlphaFold 3), and dual-use policies apply to every run. "
                "Outputs are for research use only and not for clinical or diagnostic decisions."
            ),
            "licenses_url": "/licenses",
            "terms_url": "/terms",
        },
    }
