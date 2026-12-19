"""Which backend runs a model: local → FyreFly Cloud GPU → NVIDIA (task 57, owner 2026-12-12).

Owner: "if multiple backends available let me select but go local -> fyreflygpu -> nvidia"; "if a model gets deployed to
FyreFly via Model Library, a settable timeout for the admin; also the dynamic option where all available models get
displayed, but only boot on a submitted job and are kept alive for 3 min; let the admin select which go dynamic; still
charge per GPU hour".

Backends of a model:
* ``local``   a running deployment of this Phonos (its own Docker or a paired worker), not the FyreFly target.
* ``fyrefly`` FyreFly Cloud, when this Phonos is connected and the admin put the model on FyreFly:
              - ``dynamic``  offered in Phonos all the time; a GPU boots only when a job is submitted (see
                             fyrefly_cloud_client.jobs_tick) and the relay deletes it after its idle minutes (3);
              - ``deployed`` deployed through Model Library: the GPU boots at deploy and is kept ``keep_minutes``
                             after its last use (a hold on the relay, refreshed from here; 3 min by default,
                             the same off switch as ``dynamic`` unless the admin sets a longer keep).
* ``nvidia``  NVIDIA's hosted API (the built-in default URL), when an NVIDIA key is set.

The admin may pin a backend per model (``choice``); "auto" or an unavailable choice falls back in the order above.
The router writes the chosen URL into the endpoint override table that every route and worker already reads, but only
for models it manages (a FyreFly mode or a pinned choice); every other model keeps today's behaviour.
Billing on FyreFly stays GPU time (GPU seconds × price per hour), whatever the mode.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

SETTINGS_KEY = "model_backends"
STATUS_KEY = "model_backends_status"
ROUTES_KEY = "fyrefly_cloud_routes"       # {model: forwarder port} for models on FyreFly without a deploy record
ORDER = ("local", "fyrefly", "nvidia")
# Default provider for every model (owner 2026-12-12: "use primarily FyreFly GPU or local; if no local available FyreFly
# default … a default provider which selects between NIM/FyreFly and local; exception is AlphaGenome").
PROVIDER_ORDERS = {"auto": ("local", "fyrefly", "nvidia"), "local": ("local", "nvidia", "fyrefly"),
                   "fyrefly": ("fyrefly", "local", "nvidia"), "nvidia": ("nvidia", "local", "fyrefly")}
EXCLUDED = {"alphagenome"}             # Google's own API, never routed
OFFERED_KEY = "fyrefly_cloud_offered"   # models the relay offers (cached 5 min)
OFFERED_TTL = 300
OFFERED_ERR_TTL = 20                    # negative backoff when relay fails/times out (avoids 15x10s storms)
LABELS = {"local": "This server (local)", "fyrefly": "FyreFly Cloud GPU", "nvidia": "NVIDIA cloud API"}
HOLD_REFRESH_S = 600
# Owner 2026-12-13: every FyreFly Cloud off switch defaults to 3 minutes of idle, whether the GPU was booted by a job
# ("dynamic", the relay's own idle_minutes) or by a Model Library deploy ("deployed", the hold this client sends).
DEFAULT_KEEP_MINUTES = 3
# Owner 2026-12-13: every model in the Advanced job list boots its GPU on the first job (see boot_on_job()).
AUTO_DYNAMIC = True
_LOCK = threading.RLock()
_HOLD_SENT: Dict[str, float] = {}
_MODEL_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


def _rw():
    from . import remote_workers as rw

    return rw


# --------------------------------------------------------------------------- settings
def settings(db) -> Dict[str, Any]:
    raw = _rw()._get(db, SETTINGS_KEY, {})  # noqa: SLF001
    fy = {}
    for mid, v in (raw.get("fyrefly") or {}).items():
        if isinstance(v, dict) and v.get("mode") in ("dynamic", "deployed"):
            fy[mid] = {"mode": v["mode"], "keep_minutes": int(v.get("keep_minutes") or 0)}
    return {"fyrefly": fy,
            "choice": {m: c for m, c in (raw.get("choice") or {}).items() if c in ORDER},
            "default_keep_minutes": int(raw.get("default_keep_minutes") or DEFAULT_KEEP_MINUTES),
            "default_provider": raw.get("default_provider") if raw.get("default_provider") in PROVIDER_ORDERS else "auto",
            "auto_dynamic": bool(raw.get("auto_dynamic", AUTO_DYNAMIC))}


def boot_on_job(db) -> list[str]:
    """Every model the relay offers boots a GPU on its first job ("dynamic"), unless the admin chose otherwise.

    Owner 2026-12-13: the Advanced job list must never require a manual deploy first.  A model with a pinned
    backend (``choice``) or an explicit FyreFly mode is left alone, so an admin can still keep a model local or
    off; ``auto_dynamic: false`` turns the policy off for the whole server.  Idempotent.
    """
    st = settings(db)
    if not st.get("auto_dynamic", AUTO_DYNAMIC):
        return []
    from . import fyrefly_cloud_client as fcc

    if not fcc.connected(db):
        return []
    try:
        ids = offered(db)
    except Exception:  # noqa: BLE001 - relay down: keep what is configured
        return []
    changed: list[str] = []
    for mid in ids:
        mid = str(mid or "")
        if not _MODEL_RE.match(mid) or mid in EXCLUDED:
            continue
        if mid in st["choice"] or st["fyrefly"].get(mid):
            continue  # pinned or already configured by the admin
        st["fyrefly"][mid] = {"mode": "dynamic", "keep_minutes": 0}
        changed.append(mid)
    if changed:
        _save(db, st)
        logger.info("FyreFly Cloud: %d model(s) set to boot on their first job: %s",
                    len(changed), ", ".join(sorted(changed)))
    return changed


def _save(db, st: Dict[str, Any]) -> None:
    _rw()._set(db, SETTINGS_KEY, st)  # noqa: SLF001


def save_settings(db, patch: Dict[str, Any]) -> Dict[str, Any]:
    """patch: {"default_keep_minutes": N, "fyrefly": {mid: {"mode": "off"|"dynamic"|"deployed", "keep_minutes": N}},
    "choice": {mid: "auto"|"local"|"fyrefly"|"nvidia"}} — only the models named change."""
    from .model_catalog import CATALOG_BY_ID

    st = settings(db)
    if "auto_dynamic" in patch:
        value = patch["auto_dynamic"]
        st["auto_dynamic"] = value if isinstance(value, bool) else str(value).strip().lower() not in ("0", "off", "false")
    if "default_provider" in patch:
        if patch["default_provider"] not in PROVIDER_ORDERS:
            raise ValueError("Default provider must be auto, local, fyrefly or nvidia.")
        st["default_provider"] = patch["default_provider"]
    if "default_keep_minutes" in patch:
        try:
            n = int(patch["default_keep_minutes"])
        except (TypeError, ValueError):
            raise ValueError("The keep time must be a number of minutes.") from None
        if not 1 <= n <= 1440:
            raise ValueError("The keep time must be between 1 and 1440 minutes.")
        st["default_keep_minutes"] = n
    for mid, v in (patch.get("fyrefly") or {}).items():
        if not _MODEL_RE.match(str(mid)) or mid not in CATALOG_BY_ID:
            raise ValueError(f"Unknown model: {mid}")
        mode = (v or {}).get("mode") if isinstance(v, dict) else v
        if mode in (None, "", "off"):
            st["fyrefly"].pop(mid, None)
            continue
        if mode not in ("dynamic", "deployed"):
            raise ValueError("FyreFly mode must be off, dynamic or deployed.")
        keep = int((v or {}).get("keep_minutes") or 0) if isinstance(v, dict) else 0
        if keep and not 1 <= keep <= 1440:
            raise ValueError("The keep time must be between 1 and 1440 minutes.")
        st["fyrefly"][mid] = {"mode": mode, "keep_minutes": keep}
    for mid, c in (patch.get("choice") or {}).items():
        if mid not in CATALOG_BY_ID:
            raise ValueError(f"Unknown model: {mid}")
        if c in (None, "", "auto"):
            st["choice"].pop(mid, None)
        elif c in ORDER:
            st["choice"][mid] = c
        else:
            raise ValueError("Backend must be auto, local, fyrefly or nvidia.")
    _save(db, st)
    return st


def set_fyrefly_mode(db, model_id: str, mode: Optional[str], keep_minutes: Optional[int] = None) -> None:
    save_settings(db, {"fyrefly": {model_id: {"mode": mode or "off", "keep_minutes": keep_minutes or 0}}})


def keep_minutes(db, model_id: str) -> int:
    st = settings(db)
    v = st["fyrefly"].get(model_id) or {}
    return int(v.get("keep_minutes") or st["default_keep_minutes"])


def cloud_ready(db, model_id: str) -> bool:
    """True when FyreFly Cloud can run this model for a submitted job, booting a GPU on the first one.

    This is the "waiting for its first job" state: an explicit dynamic/deployed mode, or a forwarder route the
    router already wrote for a model the relay offers.  It says nothing about a GPU being up right now — that
    is the point: the card must be offered before anyone rents one.
    """
    mid = str(model_id or "")
    if not mid or mid in EXCLUDED:
        return False
    try:
        from . import fyrefly_cloud_client as fcc

        if not fcc.connected(db):
            return False
    except Exception:  # noqa: BLE001 - no relay configured: not a FyreFly model
        return False
    mode = (settings(db)["fyrefly"].get(mid) or {}).get("mode")
    routes = _rw()._get(db, ROUTES_KEY, {}) or {}
    offered = (_rw()._get(db, OFFERED_KEY, {}) or {}).get("ids") or []
    # The relay lists only VERIFIED models (ffc_verified). An old explicit mode must not keep a model "available" that
    # the relay no longer offers (it would answer 409 not_verified). An empty offered list = not known yet: no filtering.
    if offered and mid not in offered:
        return False
    if mode in ("dynamic", "deployed"):
        return True
    return mid in routes


def mark_available(db, models: list) -> list:
    """A model FyreFly Cloud boots for its first job is a normal, selectable card — not an offline one.

    Without this, a model that is not running anywhere yet (no local container, no live worker) is filtered or
    greyed out even though submitting a job to it is exactly how it starts.
    """
    mids = {str(m.get("id")) for m in models if isinstance(m, dict) and m.get("id")}
    if not mids:
        return models
    try:
        from . import fyrefly_cloud_client as fcc

        if not fcc.connected(db):
            return models
    except Exception:  # noqa: BLE001
        return models
    st = settings(db)
    routes = _rw()._get(db, ROUTES_KEY, {}) or {}
    offered = set((_rw()._get(db, OFFERED_KEY, {}) or {}).get("ids") or [])
    for m in models:
        if not isinstance(m, dict) or m.get("retired"):
            continue
        mid = str(m.get("id") or "")
        mode = (st["fyrefly"].get(mid) or {}).get("mode")
        if offered and mid not in offered:
            continue  # the relay does not offer it (unverified): never shown as available through FyreFly Cloud
        if not (mode in ("dynamic", "deployed") or mid in routes):
            continue
        m["available"] = True
        m["is_active"] = True
        m["greyed_out"] = False
        m["fyrefly"] = {"mode": mode or "dynamic", "keep_minutes": keep_minutes(db, mid)}
    return models


# --------------------------------------------------------------------------- backends
def _nvidia_ok(db) -> bool:
    try:
        from .model_providers import resolve_nvidia_api_key

        return bool(resolve_nvidia_api_key(db=db))
    except Exception:  # noqa: BLE001
        return False


def _local(dep_rec: Optional[Dict[str, Any]]) -> Optional[str]:
    from .fyrefly_cloud_client import TARGET_ID

    d = dep_rec or {}
    if d.get("target") and d.get("target") != TARGET_ID and d.get("status") == "running" and d.get("url") \
            and d.get("live_state") not in ("exited", "stopped", "dead", "missing"):
        return d["url"]
    return None


def fyrefly_url(db, model_id: str) -> Optional[str]:
    """The local forwarder URL for this model on FyreFly Cloud (started on demand, port remembered)."""
    from . import fyrefly_cloud_client as fcc
    from .model_catalog import CATALOG_BY_ID

    if not fcc.connected(db):
        return None
    model = CATALOG_BY_ID.get(model_id) or {}
    d = fcc.dep_record(db, model_id)
    relay_url = fcc.settings(db)["url"]
    key = fcc._key(db)  # noqa: SLF001
    with _LOCK:
        routes = _rw()._get(db, ROUTES_KEY, {}) or {}  # noqa: SLF001
        from_dep = bool(d and d.get("target") == fcc.TARGET_ID and d.get("forward_port"))
        preferred = int(d["forward_port"]) if from_dep else int(routes.get(model_id) or 0)
        try:
            port = fcc._start_forwarder(model_id, relay_url, key, preferred)  # noqa: SLF001
        except OSError:
            port = fcc._start_forwarder(model_id, relay_url, key, 0)  # noqa: SLF001
        if routes.get(model_id) != port:
            routes[model_id] = port
            _rw()._set(db, ROUTES_KEY, routes)  # noqa: SLF001
        if from_dep and int(d.get("forward_port") or 0) != port:
            try:
                from . import model_deploy as dep

                url = f"http://127.0.0.1:{port}{model.get('api_path') or ''}"
                dep._save_deployment(db, model_id, dict(d, forward_port=port, url=url))  # noqa: SLF001
            except Exception:  # noqa: BLE001
                pass
    return f"http://127.0.0.1:{port}{model.get('api_path') or ''}"


def offered(db, refresh: bool = False) -> List[str]:
    """Models the connected relay offers (cached, with short negative backoff on failure)."""
    from . import fyrefly_cloud_client as fcc

    if not fcc.connected(db):
        return []
    cache = _rw()._get(db, OFFERED_KEY, {}) or {}  # noqa: SLF001
    now = time.time()
    if not refresh:
        if now - float(cache.get("at") or 0) < OFFERED_TTL:
            return list(cache.get("ids") or [])
        if now - float(cache.get("err_at") or 0) < OFFERED_ERR_TTL:
            return list(cache.get("ids") or [])
    try:
        models = fcc.relay_json(db, "/api/cloud/v1/models", timeout=10).get("models") or []
        ids = [m["id"] for m in models if isinstance(m, dict) and m.get("id")]
        compute = {m["id"]: ("cpu" if m.get("compute") == "cpu" else "gpu")
                   for m in models if isinstance(m, dict) and m.get("id")}
    except Exception as exc:  # noqa: BLE001 - relay down or not configured: keep the last list + short negative cache
        logger.info("FyreFly Cloud model list: %s", exc)
        try:
            _rw()._set(db, OFFERED_KEY, {  # noqa: SLF001
                "at": float(cache.get("at") or 0),
                "ids": list(cache.get("ids") or []),
                "compute": dict(cache.get("compute") or {}),
                "err_at": now,
            })
        except Exception:  # noqa: BLE001
            pass
        return list(cache.get("ids") or [])
    _rw()._set(db, OFFERED_KEY, {"at": now, "ids": ids, "compute": compute})  # noqa: SLF001
    try:
        fcc._set_compute_cache(compute)  # noqa: SLF001
    except Exception:  # noqa: BLE001
        pass
    return ids


def fyrefly_compute(db, model_id: str) -> str:
    """'cpu' when the relay routes ``model_id`` to FyreFly Cloud CPU, else 'gpu'."""
    cache = _rw()._get(db, OFFERED_KEY, {}) or {}  # noqa: SLF001
    cmap = cache.get("compute") or {}
    return "cpu" if cmap.get(str(model_id or "")) == "cpu" else "gpu"


def _by_default(db, model_id: str) -> bool:
    """FyreFly can serve this model because of the default provider (not an explicit per-model mode)."""
    return model_id not in EXCLUDED and model_id in offered(db)


def backends(db, model_id: str) -> Dict[str, Optional[str]]:
    """{backend: url or None (None = available with the built-in default URL, i.e. NVIDIA)} for available ones."""
    from . import fyrefly_cloud_client as fcc
    from . import model_deploy as dep

    out: Dict[str, Optional[str]] = {}
    d = dep.list_deployments(db).get(model_id)
    url = _local(d)
    if not url and d and d.get("url") and d.get("status") not in ("failed", "missing"):
        from . import ondemand  # a stopped on-demand container counts: the job starts it

        cfg = ondemand.settings(db)["models"].get(model_id) or {}
        if cfg.get("target") and cfg["target"] == d.get("target") and cfg["target"] != fcc.TARGET_ID:
            url = d["url"]
    if url:
        out["local"] = url
    st = settings(db)
    if fcc.connected(db) and model_id not in EXCLUDED and (
            model_id in st["fyrefly"] or (d or {}).get("target") == fcc.TARGET_ID or _by_default(db, model_id)):
        out["fyrefly"] = "pending"  # resolved lazily (starts a forwarder)
    if _nvidia_ok(db):
        out["nvidia"] = None
    return out


def choose(db, model_id: str) -> Optional[str]:
    av = backends(db, model_id)
    st = settings(db)
    pin = st["choice"].get(model_id)
    for b in ([pin] if pin else []) + list(PROVIDER_ORDERS[st["default_provider"]]):
        if b in av:
            return b
    return None


def managed_models(db) -> List[str]:
    from . import fyrefly_cloud_client as fcc
    from . import model_deploy as dep

    st = settings(db)
    deployed_fy = [m for m, d in dep.list_deployments(db).items() if d.get("target") == fcc.TARGET_ID]
    by_default = [m for m in offered(db) if m not in EXCLUDED] if st["default_provider"] != "nvidia" else []
    return sorted((set(st["fyrefly"]) | set(st["choice"]) | set(deployed_fy) | set(by_default)) - EXCLUDED)


def _current_override(db, model: Dict[str, Any]) -> Optional[str]:
    from .model_providers import ensure_provider_schema

    ensure_provider_schema(db)
    row = db.execute("SELECT endpoint_url FROM phonos_model_endpoint_overrides WHERE model_id = %s",
                     (model["builtin_ids"][0],)).fetchone()
    if not row:
        return None
    return str(row["endpoint_url"] if hasattr(row, "keys") else row[0]) or None


def apply(db, only: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    """Route every managed model to its backend (writes the override only when it changes)."""
    from . import model_deploy as dep
    from .model_catalog import CATALOG_BY_ID

    status = _rw()._get(db, STATUS_KEY, {})  # noqa: SLF001
    before = set(status)
    models = [only] if only else managed_models(db)
    for mid in models:
        model = CATALOG_BY_ID.get(mid)
        if not model:
            continue
        if not model.get("builtin_ids"):
            # Curated Model Library cards (no built-in route) still need a listening forwarder when offered.
            try:
                from . import library_cards as lc

                if mid in lc.CARD_MODELS and choose(db, mid) == "fyrefly":
                    fyrefly_url(db, mid)
            except Exception:  # noqa: BLE001
                pass
            continue
        try:
            av = backends(db, mid)
            pick = choose(db, mid)
            url = None
            if pick == "local":
                url = av["local"]
            elif pick == "fyrefly":
                url = fyrefly_url(db, mid)
            cur = _current_override(db, model)
            if (url or None) != (cur or None):
                with dep._STORE_LOCK:  # noqa: SLF001
                    if url:
                        dep._set_override(db, model, url, None)  # noqa: SLF001
                        dep._register_custom_model(db, model, url, None)  # noqa: SLF001
                    else:
                        dep.stop_using(db, mid)
                logger.info("Backend for %s: %s (%s)", mid, pick or "none", url or "built-in default")
            status[mid] = {"using": pick, "available": [b for b in ORDER if b in av], "at": time.time(),
                           "pinned": settings(db)["choice"].get(mid), "fyrefly": settings(db)["fyrefly"].get(mid)}
        except Exception as exc:  # noqa: BLE001 - one model must not stop the others
            logger.warning("Backend routing for %s failed: %s", mid, exc)
    if not only:
        # models no longer managed: drop a FyreFly forwarder override that nobody wants any more
        for mid in before - set(models):
            model = CATALOG_BY_ID.get(mid)
            cur = _current_override(db, model) if model else None
            if model and cur and cur.startswith("http://127.0.0.1:") and mid in (_rw()._get(db, ROUTES_KEY, {}) or {}):  # noqa: SLF001
                local = _local(dep.list_deployments(db).get(mid))
                with dep._STORE_LOCK:  # noqa: SLF001
                    if local:
                        dep._set_override(db, model, local, None)  # noqa: SLF001
                    else:
                        dep.stop_using(db, mid)
            status.pop(mid, None)
    _rw()._set(db, STATUS_KEY, status)  # noqa: SLF001
    return status


def refresh_holds(db) -> None:
    """Deployed models keep their relay hold (keep time after the last use) while they stay deployed."""
    from . import fyrefly_cloud_client as fcc

    if not fcc.connected(db):
        return
    now = time.time()
    for mid, v in settings(db)["fyrefly"].items():
        if v["mode"] != "deployed" or now - _HOLD_SENT.get(mid, 0.0) < HOLD_REFRESH_S:
            continue
        try:
            fcc.relay_json(db, f"/api/cloud/v1/models/{mid}/hold", "PUT", {"keep_minutes": keep_minutes(db, mid)})
            _HOLD_SENT[mid] = now
        except RuntimeError as exc:
            logger.info("FyreFly hold for %s: %s", mid, exc)


def tick(app) -> None:
    from .database import get_db

    with app.app_context():
        db = get_db()
        boot_on_job(db)  # a listed model never needs a manual deploy first
        if not managed_models(db):
            return
        apply(db)
        refresh_holds(db)


def overview(db) -> Dict[str, Any]:
    """For the admin UI: every model the relay offers or that is managed, with backends and mode."""
    from . import fyrefly_cloud_client as fcc
    from .model_catalog import CATALOG_BY_ID

    st = settings(db)
    status = _rw()._get(db, STATUS_KEY, {})  # noqa: SLF001
    offered, problem = [], ""
    if fcc.connected(db):
        try:
            offered = [m for m in fcc.relay_json(db, "/api/cloud/v1/models").get("models") or []]
        except RuntimeError as exc:
            problem = str(exc)
    states = {m["id"]: m.get("state") for m in offered}
    ids = sorted(set(states) | set(managed_models(db)))
    rows = []
    for mid in ids:
        m = CATALOG_BY_ID.get(mid) or {}
        av = backends(db, mid)
        rows.append({"id": mid, "name": m.get("name") or mid, "offered": mid in states, "gpu_state": states.get(mid),
                     "available": [b for b in ORDER if b in av], "using": (status.get(mid) or {}).get("using") or choose(db, mid),
                     "choice": st["choice"].get(mid, "auto"), "fyrefly": st["fyrefly"].get(mid, {"mode": "off", "keep_minutes": 0}),
                     "keep_minutes": keep_minutes(db, mid)})
    return {"models": rows, "default_keep_minutes": st["default_keep_minutes"], "order": list(PROVIDER_ORDERS[st["default_provider"]]),
            "default_provider": st["default_provider"], "excluded": sorted(EXCLUDED), "labels": LABELS,
            "connected": fcc.connected(db), "problem": problem}
