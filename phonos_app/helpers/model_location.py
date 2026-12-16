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


# Self-hosted models that are not in ENDPOINT_SPECS but read their URL from the environment.
SELF_HOSTED_ENDPOINT_ENV = {
    "cellgemma": ("PHONOS_CELLGEMMA_URL", "CELLGEMMA_API_URL"),
}


TUNNEL_LOCATION = {
    "kind": "self-hosted",
    "label": "Remote worker (Cloudflare Tunnel)",
    "detail": "Self-hosted on a paired remote worker, reached over the internet through a Cloudflare Tunnel "
              "(end-to-end encrypted). Inputs leave your network.",
    "data_leaves": True,
    "region": "",
}

CLOUD_SSH_LOCATION = {
    "kind": "self-hosted",
    "label": "Cloud GPU (SSH link)",
    "detail": "Self-hosted on a rented cloud GPU set up by Phonos, reached through an SSH link (end-to-end "
              "encrypted). Inputs leave your network and are processed at the cloud provider.",
    "data_leaves": True,
    "region": "",
}

FYREFLY_CLOUD_LOCATION = {
    "kind": "cloud",
    "label": "FyreFly Cloud GPU",
    "detail": "Runs on a spot GPU rented by FyreFly Systems at Nebius (non-US regions), started on demand and deleted "
              "when idle. Inputs leave your network to FyreFly and Nebius.",
    "data_leaves": True,
    "region": "",
}

FYREFLY_CLOUD_CPU_LOCATION = {
    "kind": "cloud",
    "compute": "cpu",
    "label": "FyreFly Cloud CPU",
    "detail": "Runs on FyreFly Cloud CPU compute, started on demand and stopped when idle. Inputs leave your network to FyreFly.",
    "data_leaves": True,
    "region": "",
}


def _fyrefly_kind_for(mid: Optional[str], db=None) -> str:
    if not mid:
        return "fyrefly"
    try:
        from . import fyrefly_cloud_client as fcc

        return "fyrefly_cpu" if fcc.model_compute(db, mid) == "cpu" else "fyrefly"
    except Exception:  # noqa: BLE001
        return "fyrefly"


def _worker_forward_kind(parsed) -> Optional[str]:
    """'lan' | 'tunnel' | 'ssh' | 'fyrefly' | 'fyrefly_cpu' when a localhost URL is Phonos's forwarder."""
    try:
        port = parsed.port
    except ValueError:
        return None
    if not port:
        return None
    try:
        from . import remote_links

        kind = remote_links.port_kind(port)
        if kind:
            return kind
        from . import fyrefly_cloud_client

        live_mid = next(
            (m for m, c in list(fyrefly_cloud_client._FWD.items()) if c.get("listener") and c["listener"].port == port),  # noqa: SLF001
            None,
        )
        if live_mid is not None:
            try:
                from flask import has_app_context

                if has_app_context():
                    from .database import get_db

                    return _fyrefly_kind_for(live_mid, get_db())
            except Exception:  # noqa: BLE001
                pass
            return _fyrefly_kind_for(live_mid, None)
        from flask import has_app_context

        if has_app_context():  # forwarders not started yet (e.g. right after a restart): ask the records
            from .database import get_db
            from . import model_deploy as dep
            from . import remote_workers as rw

            db = get_db()
            workers = rw._get(db, rw.WORKERS_KEY, {})  # noqa: SLF001
            from . import backend_router as br

            routes = rw._get(db, br.ROUTES_KEY, {}) or {}  # noqa: SLF001
            for r_mid, p in routes.items():
                if int(p or 0) == int(port):
                    return _fyrefly_kind_for(r_mid, db)  # a FyreFly forwarder the router wrote, even before it is started
            for d_mid, d in dep.list_deployments(db).items():
                if int(d.get("forward_port") or 0) == port and d.get("target") == "fyrefly-cloud":
                    return _fyrefly_kind_for(d_mid, db)
                if int(d.get("forward_port") or 0) == port and d.get("target") in workers:
                    link = workers[d["target"]].get("link")
                    return link if link in ("tunnel", "ssh") else "lan"
    except Exception:  # noqa: BLE001 - a label must never break a page
        return None
    return None


def _host_kind(url: str) -> str:
    """'nvidia' | 'google' | 'local' | 'lan' | 'tunnel' | 'ssh' | 'remote' for an endpoint URL.

    'tunnel': a model on a Local Remote Worker reached over the internet through a Cloudflare Tunnel.
    """
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
    except ValueError:
        return "remote"
    if host in ("127.0.0.1", "localhost", "::1"):
        fk = _worker_forward_kind(parsed)
        if fk:
            return fk
    if not host:
        return "remote"
    # Same rule as nim_endpoints.is_nvidia_url: "nvidia.com" or a subdomain. A bare endswith() would also
    # label look-alikes such as "evilnvidia.com" as NVIDIA's cloud.
    if host == "nvidia.com" or host.endswith(".nvidia.com"):
        return "nvidia"
    if host == "gdmscience.googleapis.com" or host.endswith(".googleapis.com"):
        return "google"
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
    overrides: Dict[str, str] = {}
    base = ""
    try:
        from flask import has_app_context

        if has_app_context():
            from .database import get_db

            db = get_db()
            try:
                for row in db.execute("SELECT model_id, endpoint_url FROM phonos_model_endpoint_overrides").fetchall():
                    d = dict(row) if hasattr(row, "keys") else {"model_id": row[0], "endpoint_url": row[1]}
                    if d.get("model_id") and d.get("endpoint_url"):
                        overrides[str(d["model_id"])] = str(d["endpoint_url"]).strip()
            except Exception:
                pass
            try:
                prow = db.execute(
                    "SELECT base_url FROM phonos_model_providers WHERE provider_id = %s",
                    ("nvidia-nim",),
                ).fetchone()
                if prow:
                    pd = dict(prow) if hasattr(prow, "keys") else {"base_url": prow[0]}
                    base = str(pd.get("base_url") or "").strip().rstrip("/")
            except Exception:
                pass
            if overrides or base:
                return overrides, base
    except Exception:
        pass
    try:
        from production import nim_endpoints  # type: ignore
        return nim_endpoints._load()  # noqa: SLF001 - cached read of the admin overrides
    except Exception:
        return {}, ""


def _related_model_ids(mid: str) -> list:
    """Built-in ids that can carry an endpoint override for ``mid`` (aliases + catalog card ids)."""
    ids = list(_endpoint_ids(mid))
    try:
        from .model_catalog import CATALOG

        for entry in CATALOG:
            builtin_ids = [str(b) for b in (entry.get("builtin_ids") or []) if b]
            if mid in builtin_ids:
                ids.extend(builtin_ids)
    except Exception:  # noqa: BLE001 - endpoint detection must never break a status page
        pass
    return list(dict.fromkeys(str(i) for i in ids if i))


def has_configured_endpoint(model_id: str, overrides: Optional[Dict[str, str]] = None,
                            nim_base: Optional[str] = None, env=None) -> bool:
    """True when an admin/operator explicitly configured a URL for a built-in model.

    Counts environment overrides (``ENDPOINT_SPECS`` and self-hosted models such as
    CellGemma), the endpoint-override table (including catalog aliases) and a
    non-NVIDIA NIM base URL.  It does *not* count the built-in NVIDIA cloud default:
    a self-hosted model with no deployment and no configured URL is not online.
    """
    import os

    mid = str(model_id or "").strip()
    if not mid:
        return False
    if overrides is None or nim_base is None:
        o, b = _endpoint_overrides()
        overrides = o if overrides is None else overrides
        nim_base = b if nim_base is None else nim_base
    env = os.environ if env is None else env

    spec = ENDPOINT_SPECS.get(mid)
    if spec and str(env.get(str(spec.get("env") or "")) or "").strip():
        return True
    for var in SELF_HOSTED_ENDPOINT_ENV.get(mid, ()):
        if str(env.get(var) or "").strip():
            return True
    for related in _related_model_ids(mid):
        if str((overrides or {}).get(related) or "").strip():
            return True
    if spec and spec.get("provider_id", "nvidia-nim") == "nvidia-nim" and nim_base:
        if _host_kind(nim_base) != "nvidia":
            return True
    return False


def locality_rank(model: Dict[str, Any]) -> int:
    """Sort priority key placing self-hosted/local models before Cloud NIM."""
    loc = model.get("runs_on") if isinstance(model.get("runs_on"), dict) else {}
    kind = str(loc.get("kind") or "")
    if not kind:
        if int(model.get("worker_count") or 0) > 0:
            kind = "local-worker"
        else:
            mode = str(model.get("endpoint_mode") or "").lower()
            url = str(model.get("worker_endpoint_url") or "").strip()
            if url:
                hk = _host_kind(url)
                kind = "local-container" if hk == "local" else ("lan" if hk == "lan" else ("cloud" if hk in ("nvidia", "google") else "self-hosted"))
            elif mode == "webhook_bridge":
                kind = "custom"
    if kind in ("local-worker", "local-container", "lan"):
        return 0
    if kind in ("self-hosted", "custom"):
        return 1
    return 2


def resolve_custom_run_location(url: Optional[str], endpoint_mode: Optional[str] = None) -> Dict[str, Any]:
    """Return ``{kind, label, detail, data_leaves, region}`` for a user/custom model."""
    mode = str(endpoint_mode or "direct_http").strip().lower()
    clean_url = str(url or "").strip()
    if mode == "webhook_bridge" or not clean_url:
        return {
            "kind": "custom",
            "label": "External worker",
            "detail": "Queued for an authenticated external worker key (wk_).",
            "data_leaves": True,
            "region": "",
        }
    hk = _host_kind(clean_url)
    if hk == "local":
        return {
            "kind": "local-container",
            "label": "Local container",
            "detail": "Self-hosted container on this server. Data stays on this machine.",
            "data_leaves": False,
            "region": "",
        }
    if hk == "lan":
        return {
            "kind": "lan",
            "label": "Lab network",
            "detail": "Self-hosted endpoint on your lab network. Data stays on your network.",
            "data_leaves": False,
            "region": "",
        }
    if hk == "tunnel":
        return dict(TUNNEL_LOCATION)
    if hk == "ssh":
        return dict(CLOUD_SSH_LOCATION)
    if hk == "fyrefly":
        return dict(FYREFLY_CLOUD_LOCATION)
    if hk == "fyrefly_cpu":
        return dict(FYREFLY_CLOUD_CPU_LOCATION)
    if hk == "nvidia":
        return {
            "kind": "cloud",
            "label": "NVIDIA cloud",
            "detail": "Sent to NVIDIA's hosted NIM API. Inputs leave this server.",
            "data_leaves": True,
            "region": "",
        }
    if hk == "google":
        return {
            "kind": "cloud",
            "label": "Google DeepMind API",
            "detail": "Sent to Google DeepMind's hosted AlphaGenome API. Inputs leave this server.",
            "data_leaves": True,
            "region": "",
        }
    return {
        "kind": "self-hosted",
        "label": "Self-hosted endpoint",
        "detail": "Self-hosted HTTP endpoint configured for this model.",
        "data_leaves": True,
        "region": "",
    }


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
    prov_low = provider.lower()
    is_google_default = ("deepmind" in prov_low or "alphagenome" in prov_low or "google" in prov_low) and "self-hosted" not in prov_low
    is_nim_default = "nvidia" in prov_low or not provider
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
        if kind == "tunnel":
            return dict(TUNNEL_LOCATION)
        if kind == "ssh":
            return dict(CLOUD_SSH_LOCATION)
        if kind == "fyrefly":
            return dict(FYREFLY_CLOUD_LOCATION)
        if kind == "fyrefly_cpu":
            return dict(FYREFLY_CLOUD_CPU_LOCATION)
        if kind == "remote":
            return {"kind": "self-hosted", "label": "Self-hosted endpoint",
                    "detail": "An endpoint your admin configured outside this network.",
                    "data_leaves": True, "region": ""}
        if kind == "google":
            where = f" ({region})" if region else ""
            return {"kind": "cloud", "label": f"Google DeepMind API{where}",
                    "detail": f"Sent to Google DeepMind's hosted AlphaGenome API{where}. Inputs leave this server.",
                    "data_leaves": True, "region": region}
        # explicit NVIDIA URL: fall through to the cloud label

    if is_google_default:
        where = f" ({region})" if region else ""
        return {"kind": "cloud", "label": f"Google DeepMind API{where}",
                "detail": f"Sent to Google DeepMind's hosted AlphaGenome API{where}. Inputs leave this server.",
                "data_leaves": True, "region": region}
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


# --------------------------------------------------------------------------- admin endpoint table
CLOUD_PREFIX = "https://health.api.nvidia.com/v1"

# Built-in model -> how its URL is resolved (mirrors the ``nim_url(...)`` calls in routes/ and
# production/). ``live`` names the route constant that holds the URL the running server uses.
ENDPOINT_SPECS: Dict[str, Dict[str, Any]] = {
    "type-0": {"env": "ESMFOLD_RE_API_URL", "path": "/biology/meta/esmfold", "live": ("api_esmfold_re", "NVIDIA_ESMFOLD_RE_URL")},
    "esmfold-re": {"env": "ESMFOLD_RE_API_URL", "path": "/biology/meta/esmfold", "live": ("api_esmfold_re", "NVIDIA_ESMFOLD_RE_URL")},
    "type-2": {"env": "ALPHAFOLD2_RE_API_URL", "path": "/biology/deepmind/alphafold2", "live": ("api_alphafold2_re", "NVIDIA_ALPHAFOLD2_RE_URL")},
    "alphafold2-re": {"env": "ALPHAFOLD2_RE_API_URL", "path": "/biology/deepmind/alphafold2", "live": ("api_alphafold2_re", "NVIDIA_ALPHAFOLD2_RE_URL")},
    "alphafold2-re-multimer": {"env": "ALPHAFOLD2_RE_MULTIMER_API_URL", "path": "/biology/deepmind/alphafold2-multimer",
                               "live": ("api_alphafold2_re", "NVIDIA_ALPHAFOLD2_RE_MULTIMER_URL")},
    "type-3": {"env": "DIFFDOCK_API_URL", "path": "/biology/mit/diffdock", "live": ("api_diffdock_re", "NVIDIA_DIFFDOCK_URL")},
    "diffdock-re": {"env": "DIFFDOCK_API_URL", "path": "/biology/mit/diffdock", "live": ("api_diffdock_re", "NVIDIA_DIFFDOCK_URL")},
    "type-4": {"env": "PROTEINMPNN_API_URL", "path": "/biology/ipd/proteinmpnn/predict", "live": ("api_proteinmpnn_re", "NVIDIA_PROTEINMPNN_URL")},
    "proteinmpnn-re": {"env": "PROTEINMPNN_API_URL", "path": "/biology/ipd/proteinmpnn/predict", "live": ("api_proteinmpnn_re", "NVIDIA_PROTEINMPNN_URL")},
    "type-8": {"env": "EVO2_API_URL", "path": "/biology/arc/evo2-40b/generate", "live": ("api_evo2", "NVIDIA_EVO2_URL")},
    "evo2": {"env": "EVO2_API_URL", "path": "/biology/arc/evo2-40b/generate", "live": ("api_evo2", "NVIDIA_EVO2_URL")},
    "type-9": {"env": "BOLTZ2_API_URL", "path": "/biology/mit/boltz2/predict", "live": ("api_boltz2", "NVIDIA_BOLTZ2_URL")},
    "boltz2-enhanced": {"env": "BOLTZ2_API_URL", "path": "/biology/mit/boltz2/predict", "live": ("api_boltz2", "NVIDIA_BOLTZ2_URL")},
    "type-12": {"env": "RFDIFFUSION_API_URL", "path": "/biology/ipd/rfdiffusion/generate", "live": ("api_rfdiffusion", "RFDIFFUSION_ENDPOINT")},
    "openfold3": {"env": "OPENFOLD3_API_URL", "path": "/biology/openfold/openfold3/predict", "live": ("api_openfold3", "NVIDIA_OPENFOLD3_URL")},
    "msa-search": {"env": "MSA_SEARCH_API_URL", "path": "/biology/colabfold/msa-search/predict", "live": ("api_msa_search", "NVIDIA_MSA_SEARCH_URL")},
    "molmim": {"env": "MOLMIM_API_URL", "path": "/biology/nvidia/molmim/generate", "live": ("api_molmim", "NVIDIA_MOLMIM_URL")},
    "genmol": {"env": "GENMOL_API_URL", "path": "/biology/nvidia/genmol/generate", "live": None},
    "alphagenome": {"env": "ALPHAGENOME_API_URL", "path": "/biology/deepmind/alphagenome/predict",
                    "default": "https://gdmscience.googleapis.com",
                    "provider_id": "alphagenome",
                    "live": ("api_alphagenome", "ALPHAGENOME_API_URL")},
}

KIND_LABELS = {
    "local": ("local-container", "This server"),
    "lan": ("lan", "Lab network"),
    "tunnel": ("self-hosted", "Remote worker (Cloudflare Tunnel)"),
    "remote": ("self-hosted", "External server"),
    "nvidia": ("cloud", "NVIDIA cloud"),
    "google": ("cloud", "Google DeepMind API"),
}


def resolve_endpoint(mid: str, overrides: Dict[str, str], base: str, env=None) -> Optional[Dict[str, Any]]:
    """Effective URL for a built-in model and *why* (same order as ``nim_endpoints.nim_url``)."""
    import os

    spec = ENDPOINT_SPECS.get(mid)
    if not spec:
        return None
    env = os.environ if env is None else env
    default = spec.get("default") or (CLOUD_PREFIX + spec["path"])
    provider_id = spec.get("provider_id", "nvidia-nim")
    explicit = (env.get(spec["env"]) or "").strip()
    if explicit:
        return {"url": explicit, "source": "env", "source_detail": spec["env"], "default": default,
                "env": spec["env"], "provider_id": provider_id}
    for i in _endpoint_ids(mid):
        if overrides.get(i):
            return {"url": overrides[i], "source": "override", "source_detail": i, "default": default,
                    "env": spec["env"], "provider_id": provider_id}
    if provider_id == "nvidia-nim" and not spec.get("default") and base and base.rstrip("/") != CLOUD_PREFIX:
        return {"url": base.rstrip("/") + spec["path"], "source": "base", "source_detail": base, "default": default,
                "env": spec["env"], "provider_id": provider_id}
    return {"url": default, "source": "default", "source_detail": "", "default": default,
            "env": spec["env"], "provider_id": provider_id}


def split_url(url: str) -> Dict[str, str]:
    """``{origin, path, host}`` for display (never includes credentials)."""
    try:
        p = urlparse(url)
        host = p.hostname or ""
        port = f":{p.port}" if p.port else ""
        return {"origin": f"{p.scheme}://{host}{port}" if host else "", "path": p.path or "", "host": host}
    except ValueError:
        return {"origin": "", "path": url, "host": ""}


def _live_url(spec: Dict[str, Any]) -> Optional[str]:
    """URL the running server resolved at import time (None when the route is not loaded).

    A route that defines ``current_<constant>()`` looks the URL up again for every request, so a changed
    endpoint applies at once and there is nothing a restart would add: report nothing for it.
    """
    import sys

    live = spec.get("live")
    if not live:
        return None
    mod = sys.modules.get(f"phonos_app.routes.{live[0]}")
    if mod is not None and callable(getattr(mod, f"current_{live[1].lower()}", None)):
        return None
    val = getattr(mod, live[1], None) if mod else None
    return str(val) if val else None


def endpoint_table(models: list, catalog: list, deployments: Dict[str, Dict[str, Any]],
                   overrides: Optional[Dict[str, str]] = None, base: Optional[str] = None, env=None) -> Dict[str, Any]:
    """Rows for Server Settings -> Endpoints: where each built-in model runs, the URL, and why."""
    if overrides is None or base is None:
        o, b = _endpoint_overrides()
        overrides = o if overrides is None else overrides
        base = b if base is None else base
    by_builtin = {}
    for c in catalog:
        for bid in c.get("builtin_ids") or []:
            by_builtin[bid] = c
    rows = []
    for m in models:
        mid = str(m.get("id") or "")
        if not mid or m.get("retired"):
            continue
        res = resolve_endpoint(mid, overrides, base, env)
        loc = resolve_run_location(m, overrides, base)
        row = {"id": mid, "name": m.get("name") or mid, "active": bool(m.get("is_active", True)),
               "workers": int(m.get("worker_count") or 0), "location": loc, "configurable": res is not None}
        if res:
            kind = _host_kind(res["url"])
            row.update(res)
            row["host_kind"] = kind
            row["display"] = split_url(res["url"])
            row["data_leaves"] = kind in ("nvidia", "google", "remote") and not row["workers"]
            row["needs_key"] = kind in ("nvidia", "google")
            row["key_provider"] = "alphagenome" if kind == "google" else ("nvidia-nim" if kind == "nvidia" else "")
            live = _live_url(ENDPOINT_SPECS[mid])
            row["live_url"] = live
            row["restart_pending"] = bool(live and live != res["url"])
        cat = by_builtin.get(mid)
        if cat:
            dep = deployments.get(cat["id"]) or {}
            row["library"] = {"id": cat["id"], "name": cat["name"], "deployable": bool(cat.get("deployable")),
                              "default_port": cat.get("default_port"), "api_path": cat.get("api_path"),
                              "deployed": bool(dep) and dep.get("status") not in ("failed", "missing"),
                              "status": dep.get("status") or "", "port": dep.get("port") or cat.get("default_port"),
                              "suggested_url": (f"http://127.0.0.1:{dep.get('port') or cat.get('default_port')}{cat.get('api_path')}"
                                                if dep and dep.get("target", "local") == "local" else "")}
        rows.append(row)
    summary: Dict[str, int] = {}
    for r in rows:
        k = (r.get("location") or {}).get("kind") or "unknown"
        summary[k] = summary.get(k, 0) + 1
    return {"rows": rows, "summary": summary, "base_url": base or CLOUD_PREFIX,
            "base_is_cloud": not base or base.rstrip("/") == CLOUD_PREFIX,
            "leaving": sum(1 for r in rows if (r.get("location") or {}).get("data_leaves"))}
