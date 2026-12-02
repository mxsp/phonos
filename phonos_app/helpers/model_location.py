"""Where a model actually runs, for the "New Job" labels.

``hosted_by`` in the model config is a static default ("NVIDIA NIM (USA)"). What really
decides where a job's data goes is, in order:

1. local GPU workers registered for the model (the MRS queue on this server),
2. an admin endpoint override (Server Settings -> Endpoints) or a NIM base URL that
   points at a self-hosted NIM / local container,
3. otherwise the configured default host (normally NVIDIA's cloud API).

The result is a small dict the UI renders as a badge; endpoint URLs are never exposed.
"""
from __future__ import annotations

import ipaddress
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlparse

LOCAL_NAMES = {"localhost", "host.docker.internal"}

# Endpoint ids the NIM routes resolve together (see ``nim_url((...))`` in routes/).
ENDPOINT_ALIASES = [
    ("alphafold2-re", "type-2"),
    ("boltz2-enhanced", "type-9"),
    ("diffdock-re", "type-3"),
    ("esmfold-re", "type-0"),
    ("evo2", "type-8"),
    ("proteinmpnn-re", "type-4"),
]


def _endpoint_ids(mid: str) -> list:
    ids = [mid]
    for group in ENDPOINT_ALIASES:
        if mid in group:
            ids += [g for g in group if g != mid]
    return ids


def _host_kind(url: str) -> str:
    """'nvidia' | 'local' | 'lan' | 'remote' for an endpoint URL."""
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return "remote"
    if not host:
        return "remote"
    if host.endswith("nvidia.com"):
        return "nvidia"
    if host in LOCAL_NAMES or host.endswith(".localhost"):
        return "local"
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_loopback:
            return "local"
        if ip.is_private or ip.is_link_local:
            return "lan"
        return "remote"
    except ValueError:
        pass
    # Single-label names (docker-compose service names such as "boltz2-nim") and
    # .local / .lan / .internal hosts are on this machine or the lab network.
    if "." not in host:
        return "local"
    if host.endswith((".local", ".lan", ".internal", ".home.arpa")):
        return "lan"
    return "remote"


def _endpoint_overrides() -> Tuple[Dict[str, str], str]:
    try:
        from production import nim_endpoints  # type: ignore
        return nim_endpoints._load()  # noqa: SLF001 - cached read of the admin overrides
    except Exception:
        return {}, ""


def resolve_run_location(model: Dict[str, Any], overrides: Optional[Dict[str, str]] = None,
                         nim_base: Optional[str] = None) -> Dict[str, Any]:
    """Return ``{kind, label, detail, data_leaves, region}`` for one model.

    kind: ``local-worker`` | ``local-container`` | ``lan`` | ``self-hosted`` | ``cloud`` | ``custom``
    """
    if overrides is None or nim_base is None:
        o, b = _endpoint_overrides()
        overrides = o if overrides is None else overrides
        nim_base = b if nim_base is None else nim_base

    mid = str(model.get("id") or "")
    workers = int(model.get("worker_count") or 0)
    hosted = model.get("hosted_by") or {}
    provider = str(hosted.get("provider") or "").strip()
    region = str(hosted.get("region") or "").strip()

    if model.get("is_custom") or model.get("custom_model") or str(mid).startswith("custom-"):
        return {"kind": "custom", "label": "Custom model", "detail": "Runs on the endpoint its owner configured.",
                "data_leaves": None, "region": ""}

    if workers > 0:
        return {"kind": "local-worker", "label": "This server",
                "detail": f"{workers} GPU worker{'s' if workers != 1 else ''} in this lab. Data stays on your network.",
                "data_leaves": False, "region": ""}

    ids = _endpoint_ids(mid) + [str(a) for a in (model.get("aliases") or []) if a]
    url = next((overrides.get(i) for i in ids if overrides.get(i)), "") if overrides else ""
    is_nim_default = "nvidia" in provider.lower() or not provider
    if not url and nim_base and is_nim_default and _host_kind(nim_base) != "nvidia":
        url = nim_base

    if url:
        kind = _host_kind(url)
        if kind == "local":
            return {"kind": "local-container", "label": "Local container",
                    "detail": "Self-hosted container on this server. Data stays on this machine.",
                    "data_leaves": False, "region": ""}
        if kind == "lan":
            return {"kind": "lan", "label": "Lab network",
                    "detail": "Self-hosted endpoint on your lab network. Data stays on your network.",
                    "data_leaves": False, "region": ""}
        if kind == "remote":
            return {"kind": "self-hosted", "label": "Self-hosted endpoint",
                    "detail": "An endpoint your admin configured outside this network.",
                    "data_leaves": True, "region": ""}
        # explicit NVIDIA URL: fall through to the cloud label

    if is_nim_default:
        where = f" ({region})" if region else ""
        return {"kind": "cloud", "label": f"NVIDIA cloud{where}",
                "detail": f"Sent to NVIDIA's hosted NIM API{where}. Inputs leave this server.",
                "data_leaves": True, "region": region}
    where = f" ({region})" if region else ""
    return {"kind": "self-hosted", "label": f"{provider}{where}",
            "detail": f"Hosted by {provider}{where}.", "data_leaves": True, "region": region}


def annotate_models(models: list) -> list:
    """Add ``runs_on`` to each model dict (in place) and return the list."""
    overrides, base = _endpoint_overrides()
    for m in models:
        try:
            m["runs_on"] = resolve_run_location(m, overrides, base)
        except Exception:  # never break the model list over a label
            m["runs_on"] = None
    return models
