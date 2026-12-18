"""FyreFly Cloud GPU, client side: a Phonos instance with a FyreFly Cloud API key runs models on the relay's
rented spot GPUs (roadmap task 56).

* Server Settings → Model Library → "FyreFly Cloud": relay URL + API key (stored sealed), tested against
  ``/api/cloud/v1/account``.
* The deploy picker then offers the target ``fyrefly-cloud``. "Deploying" a model there starts nothing locally:
  Phonos asks the relay to warm the model, opens a local forwarder ``127.0.0.1:<port>`` and points the model
  at it (endpoint override + custom model, like any self-hosted deploy). The forwarder adds the API key and,
  while the relay answers "GPU starting" (503 + Retry-After), keeps the request waiting and retries, so the
  first job after a cold start is simply slower. The relay deletes idle GPUs; the next request rents one again.
* Data location: inputs leave this network to FyreFly (relay) and Nebius (the GPU's region).
* Cost management for this instance's admins (task 57): every call through a forwarder is booked in
  ``ffc_client_usage`` with the cost the relay reports (``X-FFC-Cost-USD``), attributed to the job (user, project)
  that is running that model at the time. Admins set a monthly limit per user (default + overrides); a user over
  the limit gets an error instead of a cloud call. Overhead shares (GPU start-up/idle) are booked on the relay
  later and show up in the relay's total, which the report shows next to what was attributed here.
"""
from __future__ import annotations

import io
import json
import logging
import os
import re
import select
import socket
import threading
import time
import urllib.error
import urllib.request
import uuid
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

SETTINGS_KEY = "fyrefly_cloud_client"
LIMITS_KEY = "fyrefly_cloud_client_limits"
AUTOSTART_KEY = "fyrefly_cloud_client_autostart"
_RUNNING = ("submitted", "queued", "running", "processing", "pending", "in_progress")
TARGET_ID = "fyrefly-cloud"
# Where a Phonos finds the relay. FOUNDATION_URL is the public home of FyreFly Cloud; until it is live the relay runs
# in a VM on the dev PC (fyrefly-ops/relay-vm) and is reached by its LAN address (owner 2026-12-13).
FOUNDATION_URL = "https://stream.fyreflysystems.de"
LOCAL_RELAY_URL = os.environ.get("FYREFLY_CLOUD_LOCAL_URL", "https://192.168.178.38:8448").strip().rstrip("/")
DEFAULT_URL = (os.environ.get("FYREFLY_CLOUD_URL") or LOCAL_RELAY_URL).strip().rstrip("/")
COLD_START_WAIT = 45 * 60   # how long a request may wait for a GPU to start
RUN_TIMEOUT = 3600
_URL_RE = re.compile(r"^https?://[A-Za-z0-9.-]+(:\d{1,5})?$")
_KEY_RE = re.compile(r"^ffc_[0-9a-f]{8}_[A-Za-z0-9_-]{30,60}$")
_FWD: Dict[str, Any] = {}
_FWD_COMPUTE: Dict[str, str] = {}
_LOCK = threading.RLock()


def _set_compute_cache(mapping: Dict[str, str]) -> None:
    with _LOCK:
        for k, v in (mapping or {}).items():
            _FWD_COMPUTE[str(k)] = "cpu" if v == "cpu" else "gpu"


def model_compute(db, model_id: str) -> str:
    """'cpu' when the relay serves ``model_id`` on FyreFly Cloud CPU, else 'gpu'."""
    mid = str(model_id or "")
    if not mid:
        return "gpu"
    if db is not None:
        try:
            from . import backend_router as br

            c = br.fyrefly_compute(db, mid)
            with _LOCK:
                _FWD_COMPUTE[mid] = c
            return c
        except Exception:  # noqa: BLE001
            pass
    with _LOCK:
        return _FWD_COMPUTE.get(mid, "gpu")


def model_label(db, model_id: str) -> str:
    """'FyreFly Cloud CPU' or 'FyreFly Cloud GPU' for ``model_id``."""
    return "FyreFly Cloud CPU" if model_compute(db, model_id) == "cpu" else "FyreFly Cloud GPU"


class RelayError(RuntimeError):
    """The relay refused or could not be reached. ``code`` is the HTTP status, 0 when there was no answer."""

    def __init__(self, message: str, code: int = 0):
        super().__init__(message)
        self.code = code


def _rw():
    from . import remote_workers as rw

    return rw


def settings(db) -> Dict[str, Any]:
    return _rw()._get(db, SETTINGS_KEY, {})  # noqa: SLF001


def _key(db) -> str:
    from .data_crypto import unseal

    return unseal(SETTINGS_KEY + ".key", settings(db).get("key") or "") or ""


def connected(db) -> bool:
    s = settings(db)
    return bool(s.get("url") and s.get("key"))


def public_status(db) -> Dict[str, Any]:
    s = settings(db)
    key = _key(db)
    return {"connected": connected(db), "url": s.get("url") or DEFAULT_URL,
            "key_hint": (key[:13] + "…") if key else "", "account": s.get("account") or {},
            "checked_at": s.get("checked_at"),
            "presets": {"default": DEFAULT_URL, "local": LOCAL_RELAY_URL, "foundation": FOUNDATION_URL}}


def _call(url: str, key: str, path: str, method: str = "GET", timeout: float = 20) -> Dict[str, Any]:
    req = urllib.request.Request(url.rstrip("/") + path, method=method, data=b"" if method == "POST" else None,
                                 headers={"Authorization": f"Bearer {key}", "Accept": "application/json",
                                          "User-Agent": "phonos-fyrefly-cloud/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read(1 << 20).decode() or "{}")
    except urllib.error.HTTPError as exc:
        try:
            msg = json.loads(exc.read(65536).decode() or "{}").get("message")
        except ValueError:
            msg = None
        raise RelayError(msg or f"FyreFly Cloud answered HTTP {exc.code}", exc.code) from None
    except (urllib.error.URLError, OSError) as exc:
        raise RelayError(f"FyreFly Cloud is not reachable: {getattr(exc, 'reason', exc)}", 0) from None


def relay_json(db, path: str, method: str = "GET", body: Optional[Dict[str, Any]] = None, timeout: float = 20) -> Dict[str, Any]:
    """Call the relay with this server's key, optionally with a JSON body."""
    s = settings(db)
    data = json.dumps(body).encode() if body is not None else (b"" if method in ("POST", "PUT") else None)
    req = urllib.request.Request(s["url"].rstrip("/") + path, method=method, data=data,
                                 headers={"Authorization": f"Bearer {_key(db)}", "Accept": "application/json",
                                          "Content-Type": "application/json", "User-Agent": "phonos-fyrefly-cloud/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read(1 << 20).decode() or "{}")
    except urllib.error.HTTPError as exc:
        try:
            msg = json.loads(exc.read(65536).decode() or "{}").get("message")
        except ValueError:
            msg = None
        raise RelayError(msg or f"FyreFly Cloud answered HTTP {exc.code}", exc.code) from None
    except (urllib.error.URLError, OSError) as exc:
        raise RelayError(f"FyreFly Cloud is not reachable: {getattr(exc, 'reason', exc)}", 0) from None


def dep_record(db, model_id: str) -> Optional[Dict[str, Any]]:
    from . import model_deploy as dep

    return dep.list_deployments(db).get(model_id)


def connect(db, url: Any, key: Any) -> Dict[str, Any]:
    from .data_crypto import seal

    url = str(url or DEFAULT_URL).strip().rstrip("/")
    key = str(key or "").strip()
    if not _URL_RE.match(url):
        raise ValueError("Enter the relay address as https://host (no path).")
    if url.startswith("http://") and not re.match(r"^http://(127\.0\.0\.1|localhost|192\.168\.|10\.)", url):
        raise ValueError("Use https:// for a relay on the internet.")
    if not _KEY_RE.match(key):
        raise ValueError("That does not look like a FyreFly Cloud API key (ffc_…).")
    account = _call(url, key, "/api/cloud/v1/account")
    data = {"url": url, "key": seal(SETTINGS_KEY + ".key", key), "account": account.get("key") or {},
            "pool": account.get("pool"), "max_price_per_hour": account.get("max_price_per_hour"),
            "checked_at": time.time()}
    _rw()._set(db, SETTINGS_KEY, data)  # noqa: SLF001
    return public_status(db)


def disconnect(db) -> None:
    from . import model_deploy as dep

    for mid, d in list(dep.list_deployments(db).items()):
        if d.get("target") == TARGET_ID:
            remove_model(db, mid)
    _rw()._set(db, SETTINGS_KEY, {})  # noqa: SLF001


# --------------------------------------------------------------------------- console (health + overview)
_HEALTH_AT: Dict[str, float] = {}


def health(db, refresh_account: bool = True, timeout: float = 8.0) -> Dict[str, Any]:
    """Is the connection usable? ``state``: ``disconnected`` | ``valid`` | ``invalid`` (the relay refused the key:
    revoked, expired, wrong network) | ``unreachable`` (no answer, or a relay error). A valid check also refreshes
    the stored account figures (budget / spent) that the connection card shows."""
    s = settings(db)
    base = {"url": s.get("url") or DEFAULT_URL, "presets": {"default": DEFAULT_URL, "local": LOCAL_RELAY_URL, "foundation": FOUNDATION_URL}}
    if not connected(db):
        return {**base, "state": "disconnected", "message": "Not connected."}
    t0 = time.time()
    try:
        acc = _call(s["url"], _key(db), "/api/cloud/v1/account", timeout=timeout)
    except RelayError as exc:
        state = "invalid" if exc.code in (401, 403) else "unreachable"
        return {**base, "state": state, "message": str(exc), "http": exc.code, "latency_ms": round((time.time() - t0) * 1000),
                "checked_at": time.time(), "key_hint": (_key(db)[:13] + "…")}
    out = {**base, "state": "valid", "message": "", "latency_ms": round((time.time() - t0) * 1000), "checked_at": time.time(),
           "key_hint": (_key(db)[:13] + "…"), "key": acc.get("key") or {}, "account": acc.get("account") or {},
           "pool": bool(acc.get("pool")), "idle_minutes": acc.get("idle_minutes"),
           "max_price_per_hour": acc.get("max_price_per_hour"), "max_request_minutes": acc.get("max_request_minutes")}
    if refresh_account:
        key_info = acc.get("key") or {}
        new_account = {"name": (acc.get("account") or {}).get("name") or key_info.get("name"),
                       "budget_usd": (acc.get("account") or {}).get("monthly_budget_usd", key_info.get("budget_usd")),
                       "spent_usd": (acc.get("account") or {}).get("month_spent_usd", key_info.get("spent_usd"))}
        if new_account != {k: (s.get("account") or {}).get(k) for k in new_account} or s.get("pool") != acc.get("pool"):
            try:
                _rw()._set(db, SETTINGS_KEY, {**s, "account": {**(s.get("account") or {}), **new_account},  # noqa: SLF001
                                              "pool": acc.get("pool"), "max_price_per_hour": acc.get("max_price_per_hour"),
                                              "checked_at": time.time()})
            except Exception:  # noqa: BLE001 - a failed refresh must not hide a valid connection
                logger.debug("could not store the refreshed account", exc_info=True)
    return out


def console_data(db, month: str) -> Dict[str, Any]:
    """Everything the FyreFly Cloud console shows, in one round trip: health, the relay's models and their GPU state,
    what FyreFly charged this key this month (per day and per model) and the latest requests. Sections fail on
    their own (``errors``), so one slow answer does not blank the page."""
    from concurrent.futures import ThreadPoolExecutor

    h = health(db)
    out: Dict[str, Any] = {"health": h, "errors": {}, "month": month}
    if h["state"] != "valid":
        return out
    s = settings(db)
    url, key = s["url"], _key(db)
    first = month + "-01"
    nxt = (time.strptime(first, "%Y-%m-%d").tm_mon % 12) + 1
    year = time.strptime(first, "%Y-%m-%d").tm_year + (1 if nxt == 1 else 0)
    last_day = time.gmtime(time.mktime(time.strptime(f"{year}-{nxt:02d}-01", "%Y-%m-%d")) - 86400)
    last = time.strftime("%Y-%m-%d", last_day)
    today = time.strftime("%Y-%m-%d", time.gmtime())
    if last > today:
        last = today if today >= first else first
    jobs = {"models": "/api/cloud/v1/models",
            "days": f"/api/cloud/v1/usage?from={first}&to={last}&group_by=day",
            "by_model": f"/api/cloud/v1/usage?from={first}&to={last}&group_by=model",
            "requests": "/api/cloud/v1/requests?limit=30"}

    def one(item):
        name, path = item
        try:
            return name, _call(url, key, path, timeout=12), ""
        except RuntimeError as exc:
            return name, {}, str(exc)

    with ThreadPoolExecutor(max_workers=4) as pool:
        for name, data, err in pool.map(one, jobs.items()):
            if err:
                out["errors"][name] = err
            out[name] = data
    deployed = set()
    try:
        deployed = set(cloud_models(db))
    except Exception:  # noqa: BLE001
        pass
    for m in (out.get("models") or {}).get("models") or []:
        m["deployed"] = m.get("id") in deployed
    return out


def model_price(db, model_id: str) -> Dict[str, Any]:
    if not re.match(r"^[A-Za-z0-9_.-]{1,80}$", str(model_id or "")):
        raise ValueError("Unknown model.")
    return relay_json(db, f"/api/cloud/v1/models/{model_id}/price", timeout=15)


def virtual_target(db) -> Optional[Dict[str, Any]]:
    """The deploy-picker entry (not stored in model_targets, so Docker reconciliation never touches it)."""
    if not connected(db):
        return None
    host = re.sub(r"^https?://", "", settings(db).get("url") or "")
    acc = settings(db).get("account") or {}
    return {"id": TARGET_ID, "name": "FyreFly Cloud GPU", "kind": "fyrefly_cloud", "docker_host": "", "address": host,
            "cloud": {"budget_usd": acc.get("budget_usd"), "spent_usd": acc.get("spent_usd"),
                      "max_price_per_hour": settings(db).get("max_price_per_hour")}}


# --------------------------------------------------------------------------- deploy / remove
def deploy_model(app, db, model: Dict[str, Any], actor_id: Optional[int], on_job: Optional[bool] = None) -> str:
    """Point ``model`` at the relay. Returns a finished deploy job id for the usual job watcher.

    ``on_job``: the admin chose "Start: when a job is submitted" (owner 2026-12-13: the GPU booted at deploy although
    that was selected). Then the model goes into "dynamic" mode and no GPU is rented now. ``None`` = use the model's
    saved on-demand setting."""
    from . import model_deploy as dep

    if not connected(db):
        raise ValueError("Connect FyreFly Cloud first (Model Library → FyreFly Cloud).")
    s = settings(db)
    # Deploying through Model Library = "deployed" mode (owner 2026-12-12): the GPU boots now and the relay keeps it
    # for the admin's keep time after its last use. "Dynamic" models (backend_router) boot only on a submitted job.
    from . import backend_router as br

    if on_job is None:
        from . import ondemand

        on_job = (ondemand.settings(db)["models"].get(model["id"]) or {}).get("target") == TARGET_ID
    r = _call(s["url"], _key(db), f"/api/cloud/v1/models/{model['id']}/price")
    compute = "cpu" if str(r.get("compute") or model_compute(db, model["id"])).lower() == "cpu" else "gpu"
    is_cpu = compute == "cpu"
    label = "FyreFly Cloud CPU" if is_cpu else "FyreFly Cloud GPU"
    with _LOCK:
        _FWD_COMPUTE[model["id"]] = compute
    keep = br.keep_minutes(db, model["id"])
    if on_job or is_cpu:
        br.set_fyrefly_mode(db, model["id"], "dynamic")
        try:  # a hold from an earlier "deployed" setting would keep a GPU alive: end it
            relay_json(db, f"/api/cloud/v1/models/{model['id']}/hold", "DELETE")
        except RuntimeError:
            pass
    else:
        br.set_fyrefly_mode(db, model["id"], "deployed", keep)
        try:
            relay_json(db, f"/api/cloud/v1/models/{model['id']}/warm", "POST", {"keep_minutes": keep})
        except RuntimeError as exc:
            logger.warning("FyreFly Cloud: starting the GPU for %s failed: %s", model["id"], exc)
    port = _start_forwarder(model["id"], s["url"], _key(db))
    url = f"http://127.0.0.1:{port}{model['api_path']}"
    with dep._STORE_LOCK:  # noqa: SLF001
        dep._set_override(db, model, url, actor_id)  # noqa: SLF001
        dep._register_custom_model(db, model, url, actor_id, label=label)  # noqa: SLF001
        dep._save_deployment(db, model["id"], {"target": TARGET_ID, "status": "running", "live_state": "running",  # noqa: SLF001
                                               "url": url, "forward_port": port, "cloud": True,
                                               "device": "cpu" if is_cpu else "cuda", "compute": compute,
                                               "error": ""})
    job_id = uuid.uuid4().hex[:12]
    price = r.get("price_per_hour")
    stage = (f"{r.get('gpu')} in {r.get('region')} at ${price} per GPU hour" if price is not None
             else "no GPU offer right now")
    detail_line = (
        f"Runs on demand on {label} (stops automatically after {r.get('idle_minutes') or 10} idle minutes; no GPU charge)."
        if is_cpu else
        (f"No GPU is started now. A GPU ({stage}) starts when a job is submitted and is "
         "deleted again after its idle minutes. Charged per GPU hour.") if on_job else
        (f"Starting a GPU now ({stage}). It stays {keep} minutes after the last job, then "
         "it is deleted; the next job starts a new one. Charged per GPU hour.")
    )
    with dep._JOBS_LOCK:  # noqa: SLF001
        dep._JOBS[job_id] = {"id": job_id, "model_id": model["id"], "target": TARGET_ID, "port": port, "state": "done",  # noqa: SLF001
                             "step": "Ready", "started_at": dep._now(), "url": url, "log_total": 3,  # noqa: SLF001
                             "log": [f"Connected to {label}.", detail_line,
                                     f"Ready: {url} (forwarded to {s['url']} with your API key)."]}
    return job_id


def remove_model(db, model_id: str) -> None:
    from . import backend_router as br
    from . import model_deploy as dep

    if br.settings(db)["fyrefly"].get(model_id, {}).get("mode") == "deployed":
        br.set_fyrefly_mode(db, model_id, None)
    try:
        relay_json(db, f"/api/cloud/v1/models/{model_id}/hold", "DELETE")
    except RuntimeError:
        pass

    _stop_forwarder(model_id)
    with dep._STORE_LOCK:  # noqa: SLF001
        dep.stop_using(db, model_id)
        dep._save_deployment(db, model_id, None)  # noqa: SLF001


def is_forwarder_url(url: str, db=None) -> bool:
    """True when ``url`` points at a local FyreFly Cloud forwarder (127.0.0.1:<port>)."""
    from urllib.parse import urlsplit

    if not url:
        return False
    try:
        parts = urlsplit(str(url))
    except ValueError:
        return False
    if parts.hostname not in ("127.0.0.1", "localhost") or not parts.port:
        return False
    port = int(parts.port)
    with _LOCK:
        for cur in _FWD.values():
            lst = cur.get("listener")
            if lst and not lst.closed and lst.port == port:
                return True
    if db is not None:
        try:
            from . import backend_router as br
            from . import model_deploy as dep

            for d in dep.list_deployments(db).values():
                if d.get("target") == TARGET_ID and int(d.get("forward_port") or 0) == port:
                    return True
            routes = _rw()._get(db, br.ROUTES_KEY, {}) or {}  # noqa: SLF001
            if any(int(p or 0) == port for p in routes.values()):
                return True
        except Exception:  # noqa: BLE001
            pass
    try:
        from . import remote_links

        lo, hi = remote_links.PORT_RANGE
        if lo <= port <= hi and not remote_links.port_kind(port):
            return True
    except Exception:  # noqa: BLE001
        if 47100 <= port <= 47999:
            return True
    return False


def ensure_forwarders(db) -> None:
    """After a restart: reopen the forwarders of models deployed/routed to FyreFly Cloud on their recorded ports.

    Deduplicates by ``model_id`` with a single authoritative port (preferring ``model_deployments.forward_port``
    over ``ROUTES_KEY`` and syncing ``ROUTES_KEY``) so two entries never fight over and bounce a live listener.
    """
    from . import backend_router as br
    from . import model_deploy as dep

    if not connected(db):
        return
    s = settings(db)
    url = s["url"]
    key = _key(db)
    deps = dep.list_deployments(db)
    routes = dict(_rw()._get(db, br.ROUTES_KEY, {}) or {})  # noqa: SLF001
    fy_modes = br.settings(db)["fyrefly"]
    br_status = _rw()._get(db, br.STATUS_KEY, {}) or {}  # noqa: SLF001

    desired: Dict[str, int] = {}
    for mid, d in deps.items():
        if d.get("target") == TARGET_ID and d.get("forward_port"):
            desired[mid] = int(d["forward_port"])
    for mid, port in routes.items():
        if mid in desired or not port:
            continue
        using_fy = isinstance(br_status.get(mid), dict) and br_status[mid].get("using") == "fyrefly"
        if mid in fy_modes or using_fy:
            desired[mid] = int(port)

    routes_changed = False
    for mid, port in desired.items():
        model_compute(db, mid)
        try:
            actual = _start_forwarder(mid, url, key, port)
        except OSError as exc:
            logger.warning("FyreFly Cloud forwarder for %s (port %s): %s", mid, port, exc)
            continue
        if routes.get(mid) != actual:
            routes[mid] = actual
            routes_changed = True
    if routes_changed:
        try:
            _rw()._set(db, br.ROUTES_KEY, routes)  # noqa: SLF001
        except Exception:  # noqa: BLE001
            logger.debug("Could not sync %s after ensuring forwarders", br.ROUTES_KEY, exc_info=True)


# --------------------------------------------------------------------------- the forwarder
def _start_forwarder(model_id: str, url: str, key: str, port: int = 0) -> int:
    from . import remote_links

    with _LOCK:
        cur = _FWD.get(model_id)
        if cur and not cur["listener"].closed and (not port or cur["listener"].port == port):
            cur.update(url=url, key=key)
            return cur["listener"].port
        if cur:
            cur["listener"].close()
        cfg = {"url": url, "key": key}
        lst = remote_links._Listener(f"cloud-fwd:{model_id}", port, _forward_handler(model_id, cfg))  # noqa: SLF001
        lst.start()
        cfg["listener"] = lst
        _FWD[model_id] = cfg
        return lst.port


def _stop_forwarder(model_id: str) -> None:
    with _LOCK:
        cur = _FWD.pop(model_id, None)
    if cur:
        try:
            port = cur["listener"].port
            cur["listener"].close()
            from . import remote_links

            if remote_links.port_kind(port) in ("lan", "tunnel"):
                remote_links._PORT_KIND.pop(int(port), None)  # noqa: SLF001 - stale label after stop
        except Exception:  # noqa: BLE001
            pass


RESULT_RETRIES = 8          # a failed result poll is retried: the relay keeps the result for an hour
RESULT_RETRY_WAIT = (2, 5, 10, 20, 30, 30, 30, 30)
TRANSIENT_RETRIES = 4       # consecutive transient network errors during pre-dispatch / polling
TRANSIENT_MAX_TOTAL = 12
TRANSIENT_RETRY_WAIT = (1, 2, 4, 8)
ZERO_COST_502_RETRIES = 3   # retry zero-work relay upstream tunnel/container Connection refused hiccups
ZERO_COST_502_WAIT = (5, 10, 15)
RESPONSE_WRITE_TIMEOUT = 300


def _fetch_result(cfg: Dict[str, Any], rid: str, conn: Optional[socket.socket] = None):
    """One result poll, retried on network hiccups (2026-12-12: a single dropped poll failed a 7-minute CellGemma
    job with 502 although its answer arrived 54 s later). HTTP errors (404 = gone, 401 …) are not retried."""
    last: Optional[Exception] = None
    for attempt in range(RESULT_RETRIES + 1):
        if conn is not None and _client_disconnected(conn):
            raise ConnectionAbortedError("client disconnected")
        try:
            return urllib.request.urlopen(urllib.request.Request(
                f"{cfg['url'].rstrip('/')}/api/cloud/v1/result/{rid}",
                headers={"Authorization": f"Bearer {cfg['key']}", "User-Agent": "phonos-fyrefly-cloud/1.0"}),
                timeout=120)
        except urllib.error.HTTPError as exc:
            # Retry transient proxy errors (429/502/503/504 without X-FFC-Request-Id) right here
            # so the outer loop does NOT abandon rid and re-POST /run.
            has_req_id = bool(exc.headers and exc.headers.get("X-FFC-Request-Id"))
            if exc.code in (429, 502, 503, 504) and not has_req_id and attempt < RESULT_RETRIES:
                last = exc
                wait = _parse_retry_after(exc.headers, default=float(RESULT_RETRY_WAIT[min(attempt, len(RESULT_RETRY_WAIT) - 1)]), low=1.0, high=30.0)
                exc.close()
                logger.info("FyreFly Cloud: transient proxy HTTP %s polling %s, retrying in %.1fs", exc.code, rid, wait)
                if conn is not None:
                    if _sleep_or_disconnect(conn, wait):
                        raise ConnectionAbortedError("client disconnected") from None
                else:
                    time.sleep(wait)
                continue
            raise
        except (urllib.error.URLError, OSError) as exc:
            last = exc
            if attempt < RESULT_RETRIES:
                logger.info("FyreFly Cloud: result poll for %s failed (%s), retrying", rid, exc)
                wait = RESULT_RETRY_WAIT[min(attempt, len(RESULT_RETRY_WAIT) - 1)]
                if conn is not None:
                    if _sleep_or_disconnect(conn, wait):
                        raise ConnectionAbortedError("client disconnected") from None
                else:
                    time.sleep(wait)
    raise last  # type: ignore[misc]


def _job_cancelled(job_id: Optional[str]) -> bool:
    """True when the local job was already cancelled/finished in DB (stops orphaned 45-min cold-start polling)."""
    if not job_id:
        return False
    try:
        from .database import get_db

        with _app().app_context():
            row = get_db().execute("SELECT status FROM jobs WHERE job_id = %s", (job_id,)).fetchone()
            if not row:
                return False
            st = str((row["status"] if isinstance(row, dict) or hasattr(row, "keys") else row[0]) or "").lower()
            return st in ("cancelled", "canceled", "completed", "failed")
    except Exception:  # noqa: BLE001
        return False


def _client_disconnected(conn: socket.socket) -> bool:
    """True when the local client closed its end of ``conn`` (job timed out or was cancelled)."""
    try:
        r, _, _ = select.select([conn], [], [], 0.0)
    except (TypeError, AttributeError, ValueError):
        return False  # non-selectable mock socket in unit tests
    except OSError:
        return True
    if not r:
        return False
    try:
        return conn.recv(1, socket.MSG_PEEK) == b""
    except (TypeError, AttributeError):
        return False
    except OSError:
        return True


def _sleep_or_disconnect(conn: socket.socket, seconds: float) -> bool:
    """Sleep up to ``seconds``; return True immediately if the client closes ``conn``."""
    end = time.monotonic() + max(0.0, float(seconds))
    while True:
        if _client_disconnected(conn):
            return True
        rem = end - time.monotonic()
        if rem <= 0:
            return False
        step = min(0.5, rem)
        try:
            r, _, _ = select.select([conn], [], [], step)
        except (TypeError, AttributeError, ValueError):
            time.sleep(rem)
            return False
        except OSError:
            return True
        if r:
            if _client_disconnected(conn):
                return True
            time.sleep(min(step, 0.1))


def _read_chunked_body(conn: socket.socket, initial: bytes, max_bytes: int = 128 * 1024 * 1024) -> bytes:
    """Decode an HTTP/1.1 ``Transfer-Encoding: chunked`` request body from ``conn``."""
    buf = initial
    out = bytearray()
    while True:
        while b"\r\n" not in buf:
            chunk = conn.recv(65536)
            if not chunk:
                return bytes(out)
            buf += chunk
        size_line, _, buf = buf.partition(b"\r\n")
        size_str = size_line.split(b";", 1)[0].strip()
        try:
            size = int(size_str, 16)
        except ValueError:
            return bytes(out)
        if size == 0:
            # Consume trailing CRLF (and optional trailer headers ending in CRLF)
            while b"\r\n" not in buf:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                buf += chunk
            return bytes(out)
        if len(out) + size > max_bytes:
            raise ValueError("Request body too large.")
        need = size + 2  # chunk data + trailing \r\n
        while len(buf) < need:
            chunk = conn.recv(min(1 << 20, need - len(buf)))
            if not chunk:
                out.extend(buf[:size])
                return bytes(out)
            buf += chunk
        out.extend(buf[:size])
        buf = buf[need:]


def _resolve_caller(headers: Dict[str, str], model_id: str) -> Dict[str, Any]:
    """Identify the calling job/user/project: prefer explicit internal ``X-Phonos-*`` headers over DB guessing."""
    who: Dict[str, Any] = {}
    raw_job = (headers.get("x-phonos-job-id") or "").strip()[:128]
    raw_uid = (headers.get("x-phonos-user-id") or "").strip()
    raw_pid = (headers.get("x-phonos-project-id") or "").strip()
    if raw_job:
        who["job_id"] = raw_job
    if raw_uid.isdigit():
        who["user_id"] = int(raw_uid)
    if raw_pid.isdigit():
        who["project_id"] = int(raw_pid)
    if who:
        # Enrich missing user_id / project_id from the jobs row when job_id was supplied explicitly.
        if who.get("job_id") and (not who.get("user_id") or not who.get("project_id")):
            try:
                from .database import get_db

                with _app().app_context():
                    row = get_db().execute(
                        "SELECT creator_id, project_id FROM jobs WHERE job_id = %s",
                        (who["job_id"],),
                    ).fetchone()
                    if row:
                        r = dict(row) if not isinstance(row, dict) else row
                        if not who.get("user_id") and r.get("creator_id") is not None:
                            who["user_id"] = int(r["creator_id"])
                        if not who.get("project_id") and r.get("project_id") is not None:
                            who["project_id"] = int(r["project_id"])
            except Exception:  # noqa: BLE001 - best effort enrichment
                pass
        return who
    return _attribute(model_id)


def _is_timeout_exc(exc: Exception) -> bool:
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return True
    reason = getattr(exc, "reason", None)
    return isinstance(reason, (socket.timeout, TimeoutError))


def _parse_retry_after(headers, default: float, *, low: float = 1.0, high: float = 30.0) -> float:
    raw = headers.get("Retry-After") if headers else None
    if raw is None:
        return default
    try:
        return min(high, max(low, float(str(raw).strip())))
    except (TypeError, ValueError):
        return default


def _forward_handler(model_id: str, cfg: Dict[str, Any]):
    def handle(conn: socket.socket) -> None:
        conn.settimeout(60)
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = conn.recv(65536)
            if not chunk:
                return
            buf += chunk
            if len(buf) > 65536:
                return
        head, _, body = buf.partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        method, path, _ = (lines[0].split(" ") + ["", ""])[:3]
        headers = {}
        for ln in lines[1:]:
            k, _, v = ln.partition(":")
            headers[k.strip().lower()] = v.strip()
        if "chunked" in headers.get("transfer-encoding", "").lower():
            try:
                body = _read_chunked_body(conn, body)
            except ValueError as exc:
                msg = json.dumps({"status": "error", "message": str(exc)}).encode()
                conn.sendall(b"HTTP/1.1 413 Payload Too Large\r\nContent-Type: application/json\r\nConnection: close\r\n"
                             b"Content-Length: " + str(len(msg)).encode() + b"\r\n\r\n" + msg)
                return
        else:
            length = int(headers.get("content-length") or 0)
            while len(body) < length:
                chunk = conn.recv(min(1 << 20, length - len(body)))
                if not chunk:
                    return
                body += chunk
        sub = path.lstrip("/")
        target = f"{cfg['url'].rstrip('/')}/api/cloud/v1/run/{model_id}/{sub}"
        who = _resolve_caller(headers, model_id) if method in ("POST", "PUT") else {}
        block = _limit_problem(who) if method in ("POST", "PUT") else ""
        if block:
            msg = json.dumps({"status": "error", "message": block,
                              "error": {"code": "user_limit_reached", "message": block}}).encode()
            conn.sendall(b"HTTP/1.1 402 Payment Required\r\nContent-Type: application/json\r\nConnection: close\r\n"
                         b"Content-Length: " + str(len(msg)).encode() + b"\r\n\r\n" + msg)
            return
        # Internal X-Phonos-* headers are never forwarded upstream (allowlist only).
        fwd_headers = {k: v for k, v in headers.items()
                       if k in ("content-type", "accept", "nvcf-poll-seconds", "x-request-id", "idempotency-key")}
        fwd_headers["Authorization"] = f"Bearer {cfg['key']}"
        fwd_headers["User-Agent"] = "phonos-fyrefly-cloud/1.0"
        if who.get("user_id"):
            fwd_headers["X-FFC-Client-Tag"] = f"u{who['user_id']}/p{who.get('project_id') or 0}"
        fwd_headers["X-FFC-Ticket"] = uuid.uuid4().hex  # one per request, kept across retries: fair queue on the relay
        if method in ("POST", "PUT"):
            idem_val = fwd_headers.pop("idempotency-key", "") or f"fwd-{uuid.uuid4().hex}"
            fwd_headers["Idempotency-Key"] = idem_val
        if not _may_autostart_now(who.get("user_id"), model_id):
            fwd_headers["X-FFC-No-Start"] = "1"  # this user may use a running GPU but not start one
        deadline = time.monotonic() + COLD_START_WAIT
        transient_consec = 0
        transient_total = 0
        zero_502_retries = 0
        while True:
            if _client_disconnected(conn) or _job_cancelled(who.get("job_id")):
                logger.info("FyreFly Cloud: client disconnected or job cancelled while waiting for %s; stopping poll", model_id)
                if who.get("job_id"):
                    _job_progress(who["job_id"], None)
                return
            req = urllib.request.Request(target, data=body if method in ("POST", "PUT") else None, method=method,
                                         headers=fwd_headers)
            attempt_started = time.monotonic()
            active_rid: Optional[str] = None
            try:
                resp = urllib.request.urlopen(req, timeout=RUN_TIMEOUT)
                status, rhead, rbody = resp.status, resp.headers, resp
                rid = resp.headers.get("X-FFC-Request-Id") if status == 202 else None
                while rid:  # long call: the relay answers 202 + id within ~50 s; fetch the result until it is done
                    active_rid = rid
                    resp.close()
                    if _client_disconnected(conn) or _job_cancelled(who.get("job_id")):
                        logger.info("FyreFly Cloud: client disconnected or job cancelled while polling %s (%s)", model_id, rid)
                        if who.get("job_id"):
                            _job_progress(who["job_id"], None)
                        return
                    resp = _fetch_result(cfg, rid, conn=conn)
                    status, rhead, rbody = resp.status, resp.headers, resp
                    rid = resp.headers.get("X-FFC-Request-Id") if status == 202 else None
            except ConnectionAbortedError:
                if who.get("job_id"):
                    _job_progress(who["job_id"], None)
                return
            except urllib.error.HTTPError as exc:
                if exc.code == 502 and method in ("POST", "PUT") and zero_502_retries < ZERO_COST_502_RETRIES and time.monotonic() < deadline:
                    raw_err = b""
                    try:
                        raw_err = exc.read(65536) or b""
                    except OSError:
                        pass
                    try:
                        gpu_s = float(exc.headers.get("X-FFC-GPU-Seconds") or 0.0) if exc.headers else 0.0
                        cost_usd = float(exc.headers.get("X-FFC-Cost-USD") or 0.0) if exc.headers else 0.0
                    except (TypeError, ValueError):
                        gpu_s, cost_usd = 999.0, 999.0
                    retryable_hdr = bool(exc.headers and exc.headers.get("X-FFC-Retryable") == "1")
                    err_text = raw_err.decode("utf-8", errors="replace")
                    is_zero_refused = retryable_hdr or (
                        gpu_s <= 1.0
                        and cost_usd <= 0.0
                        and "upstream_error" in err_text
                        and (
                            "Connection refused" in err_text
                            or "RemoteDisconnected" in err_text
                            or "Broken pipe" in err_text
                            or "Connection reset by peer" in err_text
                            or "EOF occurred" in err_text
                        )
                    )
                    if is_zero_refused:
                        exc.close()
                        wait = ZERO_COST_502_WAIT[min(zero_502_retries, len(ZERO_COST_502_WAIT) - 1)]
                        zero_502_retries += 1
                        # Rotate Idempotency-Key so a relay that cached the 502 executes a fresh upstream call.
                        fwd_headers["Idempotency-Key"] = f"fwd-{uuid.uuid4().hex}"
                        logger.info(
                            "FyreFly Cloud: zero-cost 502 upstream refusal for %s (retry %d/%d in %ss)",
                            model_id, zero_502_retries, ZERO_COST_502_RETRIES, wait,
                        )
                        if who.get("job_id"):
                            _ck = model_compute(None, model_id)
                            _job_progress(who["job_id"], {"progress": {"label": "Reconnecting to cloud CPU" if _ck == "cpu" else "Reconnecting to cloud GPU", "pct": None}},
                                          prefix="FyreFly Cloud CPU" if _ck == "cpu" else "FyreFly Cloud GPU", kind=_ck)
                        remaining = max(0.0, deadline - time.monotonic())
                        if _sleep_or_disconnect(conn, min(wait, remaining)):
                            if who.get("job_id"):
                                _job_progress(who["job_id"], None)
                            return
                        continue
                    exc.close()
                    status, rhead, rbody = exc.code, exc.headers, io.BytesIO(raw_err)
                    break
                if exc.code in (503, 429) and method in ("POST", "PUT") and time.monotonic() < deadline:
                    transient_consec = 0
                    if exc.code == 429:
                        wait = _parse_retry_after(exc.headers, default=5.0, low=1.0, high=60.0)
                    else:
                        wait = _parse_retry_after(exc.headers, default=10.0, low=1.0, high=30.0)
                    raw_err = b""
                    try:
                        raw_err = exc.read(65536) or b""
                        parsed_err = json.loads(raw_err.decode() or "{}")
                        info = parsed_err if isinstance(parsed_err, dict) else {}
                    except (ValueError, OSError):
                        info = {}
                    exc.close()
                    err_obj = info.get("error") if isinstance(info.get("error"), dict) else {}
                    if err_obj.get("code") == "pool_off":
                        status, rhead, rbody = exc.code, exc.headers, io.BytesIO(raw_err)
                        break
                    if exc.code == 429 and not info.get("progress"):
                        info = dict(info, progress={"label": "Waiting for an available GPU slot", "pct": None})
                    if who.get("job_id"):
                        _ck = "cpu" if info.get("compute") == "cpu" or model_compute(None, model_id) == "cpu" else "gpu"
                        _job_progress(who["job_id"], info,
                                      prefix="FyreFly Cloud CPU" if _ck == "cpu" else "FyreFly Cloud GPU", kind=_ck)  # the user's loading bar
                    remaining = max(0.0, deadline - time.monotonic())
                    if remaining <= 0:
                        status, rhead, rbody = exc.code, exc.headers, io.BytesIO(raw_err)
                        break
                    if _sleep_or_disconnect(conn, min(wait, remaining)):
                        logger.info("FyreFly Cloud: client disconnected during HTTP %s wait for %s", exc.code, model_id)
                        if who.get("job_id"):
                            _job_progress(who["job_id"], None)
                        return
                    continue
                status, rhead, rbody = exc.code, exc.headers, exc
            except (urllib.error.URLError, OSError) as exc:
                elapsed = time.monotonic() - attempt_started
                long_read_timeout = _is_timeout_exc(exc) and elapsed >= 30.0
                if (
                    method in ("POST", "PUT")
                    and not active_rid
                    and not long_read_timeout
                    and transient_consec < TRANSIENT_RETRIES
                    and transient_total < TRANSIENT_MAX_TOTAL
                    and time.monotonic() < deadline
                ):
                    wait = TRANSIENT_RETRY_WAIT[min(transient_consec, len(TRANSIENT_RETRY_WAIT) - 1)]
                    transient_consec += 1
                    transient_total += 1
                    logger.info("FyreFly Cloud: transient error reaching relay for %s (%s), retry %d/%d in %ss",
                                model_id, exc, transient_consec, TRANSIENT_RETRIES, wait)
                    remaining = max(0.0, deadline - time.monotonic())
                    if _sleep_or_disconnect(conn, min(wait, remaining)):
                        if who.get("job_id"):
                            _job_progress(who["job_id"], None)
                        return
                    continue
                if who.get("job_id"):
                    _job_progress(who["job_id"], None)
                msg = json.dumps({"status": "error", "message": f"FyreFly Cloud not reachable: {exc}"}).encode()
                try:
                    conn.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Type: application/json\r\nConnection: close\r\n"
                                 b"Content-Length: " + str(len(msg)).encode() + b"\r\n\r\n" + msg)
                except OSError:
                    pass
                return
            break
        if who.get("job_id"):
            _job_progress(who["job_id"], None)  # the GPU answered: no start bar any more
        if rhead.get("X-FFC-Cost-USD") is not None:
            _book(model_id, who, status, rhead)
        out = [f"HTTP/1.1 {status} {getattr(rbody, 'reason', '') or 'OK'}"]
        for k, v in rhead.items():
            if k.lower() not in ("connection", "transfer-encoding", "keep-alive"):
                out.append(f"{k}: {v}")
        out.append("Connection: close")
        try:
            conn.settimeout(RESPONSE_WRITE_TIMEOUT)
            conn.sendall(("\r\n".join(out) + "\r\n\r\n").encode("latin-1"))
            while True:
                chunk = rbody.read(65536)
                if not chunk:
                    break
                conn.sendall(chunk)
        except OSError:
            logger.debug("FyreFly Cloud: client closed connection while receiving %s response", model_id)
        finally:
            rbody.close()
    return handle


# --------------------------------------------------------------------------- cost management (task 57)
_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS ffc_client_usage (
        id TEXT PRIMARY KEY, at DOUBLE PRECISION, day TEXT, model TEXT, user_id INTEGER, project_id INTEGER,
        job_id TEXT, gpu_seconds DOUBLE PRECISION DEFAULT 0, cost_usd DOUBLE PRECISION DEFAULT 0, status INTEGER,
        region TEXT)""",
    "CREATE INDEX IF NOT EXISTS ffc_client_usage_day ON ffc_client_usage (day)",
)


def _ensure(db) -> None:
    for stmt in _SCHEMA:
        db.execute(stmt)
    db.commit()


def _app():
    from ..app import app

    return app


def _model_names(model_id: str, db=None) -> list:
    from .model_catalog import CATALOG_BY_ID

    m = CATALOG_BY_ID.get(model_id) or {}
    names = {model_id, model_id.replace("_", "-"), model_id.replace("-", "_"), str(m.get("name") or "")}
    for bid in m.get("builtin_ids") or ():
        if bid:
            names.add(str(bid))
    try:  # keep old stored job ids attributable after the canonical-id rename
        from .models import MODEL_ID_ALIASES, canonical_model_id

        for alias in MODEL_ID_ALIASES:
            if canonical_model_id(alias) == model_id:
                names.add(alias)
    except Exception:  # noqa: BLE001
        pass
    if db is not None:
        try:
            reg = _rw()._get(db, "model_custom_ids", {}) or {}  # noqa: SLF001
            info = reg.get(model_id)
            if isinstance(info, dict) and info.get("id"):
                names.add(f"user-model-{int(info['id'])}")
        except Exception:  # noqa: BLE001
            pass
        try:
            api_path = str(m.get("api_path") or "").strip()
            m_name_low = str(m.get("name") or "").strip().lower()
            rows = db.execute(
                "SELECT id, model_id, model_name, worker_endpoint_url FROM user_models WHERE is_active = 1"
            ).fetchall() or []
            for row in rows:
                r = dict(row) if not isinstance(row, dict) else row
                um_id = r.get("id")
                if not um_id:
                    continue
                ep = str(r.get("worker_endpoint_url") or "")
                um_name = str(r.get("model_name") or "").strip().lower()
                um_slug = str(r.get("model_id") or "").strip().lower()
                if (
                    (api_path and api_path in ep)
                    or um_slug == model_id.lower()
                    or (m_name_low and (um_name == m_name_low or um_name.startswith(m_name_low + " (")))
                ):
                    names.add(f"user-model-{int(um_id)}")
                    if um_slug:
                        names.add(um_slug)
        except Exception:  # noqa: BLE001
            pass
    return sorted(n.lower() for n in names if n)


def _attribute(model_id: str) -> Dict[str, Any]:
    """The job (user, project) that is calling this model now: the most recently updated unfinished job for it.
    Empty when none or when several users have such jobs (then the call is booked as unattributed)."""
    try:
        from .database import get_db

        with _app().app_context():
            db = get_db()
            names = _model_names(model_id, db=db)
            marks = ",".join(["%s"] * len(names))
            st = ",".join(["%s"] * len(_RUNNING))
            rows = db.execute(f"SELECT job_id, creator_id, project_id FROM jobs WHERE LOWER(model) IN ({marks}) "  # noqa: S608
                              f"AND status IN ({st}) ORDER BY updated_at DESC LIMIT 10", (*names, *_RUNNING)).fetchall()
            rows = [dict(r) if not isinstance(r, dict) else r for r in rows or []]
            users = {r.get("creator_id") for r in rows}
            if len(users) != 1:
                return {}
            r = rows[0]
            return {"user_id": r.get("creator_id"), "project_id": r.get("project_id"), "job_id": r.get("job_id")}
    except Exception as exc:  # noqa: BLE001 - attribution is best effort
        logger.debug("FyreFly Cloud attribution for %s failed: %s", model_id, exc)
        return {}


def limits(db) -> Dict[str, Any]:
    """Per-user monthly limits: USD and GPU-hour contingents (owner 2026-12-12 "let me set contingents for users")."""
    raw = _rw()._get(db, LIMITS_KEY, {})  # noqa: SLF001
    return {"default_user_monthly_usd": float(raw.get("default_user_monthly_usd") or 0),
            "users": {str(k): float(v) for k, v in (raw.get("users") or {}).items()},
            "default_user_monthly_gpu_hours": float(raw.get("default_user_monthly_gpu_hours") or 0),
            "users_gpu_hours": {str(k): float(v) for k, v in (raw.get("users_gpu_hours") or {}).items()},
            "warn_pct": float(raw.get("warn_pct") or 80)}


def save_limits(db, data: Dict[str, Any]) -> Dict[str, Any]:
    def num(v, label, hi=100000.0):
        try:
            x = round(float(v or 0), 2)
        except (TypeError, ValueError):
            raise ValueError(f"{label} must be a number.") from None
        if not 0 <= x <= hi:
            raise ValueError(f"{label} must be between 0 and {hi:g}.")
        return x

    cur = limits(db)
    if "default_user_monthly_usd" in data:
        cur["default_user_monthly_usd"] = num(data["default_user_monthly_usd"], "The default limit")
    if "default_user_monthly_gpu_hours" in data:
        cur["default_user_monthly_gpu_hours"] = num(data["default_user_monthly_gpu_hours"], "The default GPU-hour contingent", 10000)
    if "users_gpu_hours" in data:
        hrs = {}
        for uid, v in (data.get("users_gpu_hours") or {}).items():
            if not str(uid).isdigit():
                raise ValueError("User ids must be numbers.")
            if v is None or v == "":
                continue
            hrs[str(int(uid))] = num(v, "A GPU-hour contingent", 10000)
        cur["users_gpu_hours"] = hrs
    if "warn_pct" in data:
        cur["warn_pct"] = max(10.0, num(data["warn_pct"], "Warn at", 100))
    if "users" in data:
        users = {}
        for uid, v in (data.get("users") or {}).items():
            if not str(uid).isdigit():
                raise ValueError("User ids must be numbers.")
            if v is None or v == "":
                continue
            users[str(int(uid))] = num(v, "A user limit")
        cur["users"] = users
    _rw()._set(db, LIMITS_KEY, cur)  # noqa: SLF001
    return cur


def _month_first(ts: Optional[float] = None) -> str:
    import datetime as _dt

    return _dt.datetime.fromtimestamp(ts or time.time(), _dt.timezone.utc).strftime("%Y-%m-01")


def user_month_spend(db, user_id: int) -> float:
    _ensure(db)
    r = db.execute("SELECT COALESCE(SUM(cost_usd), 0) AS s FROM ffc_client_usage WHERE user_id = %s AND day >= %s",
                   (int(user_id), _month_first())).fetchone()
    return round(float((dict(r) if not isinstance(r, dict) else r).get("s") or 0), 4)


def user_month_gpu_hours(db, user_id: int) -> float:
    _ensure(db)
    r = db.execute("SELECT COALESCE(SUM(gpu_seconds), 0) AS s FROM ffc_client_usage WHERE user_id = %s AND day >= %s",
                   (int(user_id), _month_first())).fetchone()
    return round(float((dict(r) if not isinstance(r, dict) else r).get("s") or 0) / 3600, 4)


def user_contingent(db, user_id: Optional[int]) -> Dict[str, Any]:
    """What a user has used of their limits this month (shown to the user)."""
    lim = limits(db)
    if not user_id:
        return {}
    usd_cap = lim["users"].get(str(user_id), lim["default_user_monthly_usd"])
    h_cap = lim["users_gpu_hours"].get(str(user_id), lim["default_user_monthly_gpu_hours"])
    return {"usd_used": user_month_spend(db, user_id), "usd_limit": usd_cap,
            "gpu_hours_used": user_month_gpu_hours(db, user_id), "gpu_hours_limit": h_cap}


def _limit_problem(who: Dict[str, Any]) -> str:
    uid = who.get("user_id")
    if not uid:
        return ""
    try:
        from .database import get_db

        with _app().app_context():
            db = get_db()
            lim = limits(db)
            cap = lim["users"].get(str(uid), lim["default_user_monthly_usd"])
            if cap and user_month_spend(db, uid) >= cap:
                return (f"Your FyreFly Cloud GPU limit for this month (${cap:.2f}) is reached. "
                        "Ask an admin of this Phonos to raise it.")
            hcap = lim["users_gpu_hours"].get(str(uid), lim["default_user_monthly_gpu_hours"])
            if hcap and user_month_gpu_hours(db, uid) >= hcap:
                return (f"Your GPU contingent for this month ({hcap:g} GPU hours) is used up. "
                        "Ask an admin of this Phonos to raise it.")
    except Exception as exc:  # noqa: BLE001
        logger.debug("FyreFly Cloud limit check failed: %s", exc)
    return ""


def _book(model_id: str, who: Dict[str, Any], status: int, headers) -> None:
    import datetime as _dt

    try:
        from .database import get_db

        cost = float(headers.get("X-FFC-Cost-USD") or 0)
        secs = float(headers.get("X-FFC-GPU-Seconds") or 0)
        now = time.time()
        with _app().app_context():
            db = get_db()
            _ensure(db)
            db.execute("INSERT INTO ffc_client_usage (id, at, day, model, user_id, project_id, job_id, gpu_seconds, "
                       "cost_usd, status, region) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                       ((headers.get("X-FFC-Request-Id") or uuid.uuid4().hex)[:64], now,
                        _dt.datetime.fromtimestamp(now, _dt.timezone.utc).strftime("%Y-%m-%d"), model_id,
                        who.get("user_id"), who.get("project_id"), who.get("job_id"), secs, cost, int(status or 0),
                        (headers.get("X-FFC-Region") or "")[:40]))
            db.commit()
    except Exception as exc:  # noqa: BLE001 - never break the model call over bookkeeping
        logger.warning("FyreFly Cloud: booking a call for %s failed: %s", model_id, exc)


def usage_report(db, month: str) -> Dict[str, Any]:
    """What this instance's users spent on FyreFly Cloud in ``month`` (YYYY-MM), with limits and the relay's view."""
    import datetime as _dt

    _ensure(db)
    y, m = (int(x) for x in month.split("-"))
    first = f"{month}-01"
    last = (_dt.date(y + (m == 12), m % 12 + 1, 1) - _dt.timedelta(days=1)).isoformat()
    rows = [dict(r) if not isinstance(r, dict) else r for r in db.execute(
        "SELECT * FROM ffc_client_usage WHERE day >= %s AND day <= %s ORDER BY at DESC", (first, last)).fetchall() or []]
    names: Dict[Any, str] = {}
    projects: Dict[Any, str] = {}
    try:
        for r in db.execute("SELECT id, username FROM users").fetchall() or []:
            r = dict(r) if not isinstance(r, dict) else r
            names[r["id"]] = r.get("username") or f"user {r['id']}"
        for r in db.execute("SELECT id, name FROM projects").fetchall() or []:
            r = dict(r) if not isinstance(r, dict) else r
            projects[r["id"]] = r.get("name") or f"project {r['id']}"
    except Exception:  # noqa: BLE001
        pass
    lim = limits(db)

    def group(key, label):
        out: Dict[Any, Dict[str, Any]] = {}
        for r in rows:
            k = r.get(key)
            o = out.setdefault(k, {"id": k, "name": label(k), "calls": 0, "gpu_seconds": 0.0, "cost_usd": 0.0})
            o["calls"] += 1
            o["gpu_seconds"] += float(r.get("gpu_seconds") or 0)
            o["cost_usd"] += float(r.get("cost_usd") or 0)
        res = sorted(out.values(), key=lambda o: -o["cost_usd"])
        for o in res:
            o["gpu_seconds"] = round(o["gpu_seconds"], 1)
            o["cost_usd"] = round(o["cost_usd"], 4)
        return res

    by_user = group("user_id", lambda k: names.get(k, f"user {k}") if k else "unattributed")
    for u in by_user:
        cap = lim["users"].get(str(u["id"]), lim["default_user_monthly_usd"]) if u["id"] else 0
        u["limit_usd"] = cap
        u["used_pct"] = round(100 * u["cost_usd"] / cap, 1) if cap else None
        u["gpu_hours"] = round(u["gpu_seconds"] / 3600, 3)
        hcap = lim["users_gpu_hours"].get(str(u["id"]), lim["default_user_monthly_gpu_hours"]) if u["id"] else 0
        u["gpu_hours_limit"] = hcap
        u["gpu_hours_pct"] = round(100 * u["gpu_hours"] / hcap, 1) if hcap else None
    daily: Dict[str, float] = {}
    for r in rows:
        daily[r["day"]] = daily.get(r["day"], 0.0) + float(r.get("cost_usd") or 0)
    relay = None
    if connected(db) and month == _month_first()[:7]:
        try:
            relay = _call(settings(db)["url"], _key(db), f"/api/cloud/v1/usage?from={first}&to={min(last, _dt.date.today().isoformat())}&group_by=kind", timeout=8)
        except RuntimeError as exc:
            relay = {"error": str(exc)}
    return {"month": month, "total_usd": round(sum(float(r.get("cost_usd") or 0) for r in rows), 4),
            "calls": len(rows), "by_user": by_user,
            "by_project": group("project_id", lambda k: projects.get(k, f"project {k}") if k else "unattributed"),
            "by_model": group("model", lambda k: str(k)), "daily": [{"day": d, "cost_usd": round(v, 4)} for d, v in sorted(daily.items())],
            "limits": lim, "users": [{"id": k, "name": v} for k, v in sorted(names.items(), key=lambda kv: str(kv[1]).lower())][:500],
            "relay": relay, "account": settings(db).get("account") or {}}


# --------------------------------------------------------------------------- warm-up on open (task 57 round 3)
_PREWARM: Dict[str, float] = {}
PREWARM_EVERY_S = 60


def cloud_models(db) -> list:
    """Models whose jobs currently go to FyreFly Cloud: deployed there, or routed there (dynamic) by backend_router."""
    from . import backend_router as br
    from . import model_deploy as dep

    out = {mid for mid, d in dep.list_deployments(db).items() if d.get("target") == TARGET_ID}
    status = _rw()._get(db, br.STATUS_KEY, {})  # noqa: SLF001
    out |= {mid for mid, s in status.items() if isinstance(s, dict) and s.get("using") == "fyrefly"}
    return sorted(out)


def prewarm(db, model_id: str) -> bool:
    """Ask the relay to get a GPU ready for ``model_id`` (deployed to FyreFly Cloud), at most once a minute per
    model, in the background. True if a warm-up was sent."""
    if not connected(db) or model_id not in cloud_models(db):
        return False
    now = time.time()
    with _LOCK:
        if now - _PREWARM.get(model_id, 0.0) < PREWARM_EVERY_S:
            return False
        _PREWARM[model_id] = now
    url, key = settings(db)["url"], _key(db)

    def go():
        try:
            _call(url, key, f"/api/cloud/v1/models/{model_id}/warm", method="POST", timeout=15)
        except RuntimeError as exc:
            logger.info("FyreFly Cloud warm-up for %s: %s", model_id, exc)
    threading.Thread(target=go, daemon=True, name=f"ffc-prewarm-{model_id}").start()
    return True


def prewarm_from_page(db, context: Any, user_id: Optional[int] = None) -> list:
    """A user opened a page: warm the cloud models it names (route, title, entity), so the GPU starts while they
    fill in the form."""
    try:
        models = cloud_models(db)
    except Exception:  # noqa: BLE001
        return []
    if not models or not isinstance(context, dict):
        return []
    text = " ".join(str(context.get(k) or "") for k in ("route", "title")).lower()
    ent = context.get("entity") or {}
    if isinstance(ent, dict):
        text += " " + " ".join(str(ent.get(k) or "") for k in ("type", "id", "label")).lower()
    words = set(re.split(r"[^a-z0-9_-]+", text))
    on_job = only_on_job(db)
    return [m for m in models if (m.lower() in words or m.lower().replace("-", "") in words)
            and m not in on_job and may_autostart(db, user_id, m) and prewarm(db, m)]


def only_on_job(db) -> set:
    """Models whose GPU may boot only when a job is submitted, never because a page names them: "dynamic" mode,
    or the Start setting "when a job is submitted" on FyreFly Cloud (owner 2026-12-13: opening OmegaFold booted
    a Nebius GPU although "on submitted job" was selected)."""
    from . import backend_router as br
    from . import ondemand

    out = {mid for mid, v in br.settings(db)["fyrefly"].items() if v.get("mode") == "dynamic"}
    out |= {mid for mid, v in ondemand.settings(db)["models"].items() if v.get("target") == TARGET_ID}
    return out


# --------------------------------------------------------------------------- autostart rights (task 57 round 4)
# Who may make FyreFly Cloud start a GPU (it costs money from the first minute): a default, per model and per user.
# Allowed: submitting a job (or opening the model's page) starts the GPU at once. Not allowed: the user's jobs use a
# GPU that is already running (warm hours, another user, the admin's "Start now"), else they fail with a clear message.
_SEEN_JOBS: Dict[str, float] = {}


def autostart_rules(db) -> Dict[str, Any]:
    raw = _rw()._get(db, AUTOSTART_KEY, {})  # noqa: SLF001
    return {"default": bool(raw.get("default", True)),
            "models": {str(k): bool(v) for k, v in (raw.get("models") or {}).items()},
            "users": {str(k): bool(v) for k, v in (raw.get("users") or {}).items()},
            "on_submit": bool(raw.get("on_submit", True))}


def save_autostart(db, data: Dict[str, Any]) -> Dict[str, Any]:
    cur = autostart_rules(db)
    if "default" in data:
        cur["default"] = bool(data["default"])
    if "on_submit" in data:
        cur["on_submit"] = bool(data["on_submit"])
    for k, check in (("models", lambda x: bool(re.match(r"^[a-z0-9][a-z0-9._-]{0,63}$", x))), ("users", str.isdigit)):
        if k in data:
            if not isinstance(data[k], dict):
                raise ValueError(f"{k} must map ids to true/false.")
            vals = {}
            for i, v in data[k].items():
                if not check(str(i)):
                    raise ValueError(f"Bad id in {k}: {i}")
                if v is None or v == "":
                    continue
                vals[str(int(i)) if k == "users" else str(i)] = bool(v)
            cur[k] = vals
    _rw()._set(db, AUTOSTART_KEY, cur)  # noqa: SLF001
    return cur


def may_autostart(db, user_id: Optional[int], model_id: str) -> bool:
    r = autostart_rules(db)
    if r["models"].get(model_id) is False:
        return False
    if user_id is not None and str(user_id) in r["users"]:
        return r["users"][str(user_id)]
    return r["default"]


def _may_autostart_now(user_id: Optional[int], model_id: str) -> bool:
    try:
        from .database import get_db

        with _app().app_context():
            return may_autostart(get_db(), user_id, model_id)
    except Exception:  # noqa: BLE001 - when unsure, behave as before (start)
        return True


def jobs_tick(app) -> list:
    """Every few seconds: new unfinished jobs on models deployed to FyreFly Cloud start their GPU at once, if the
    job's user may (the job itself may still sit in Phonos' queue for a while). Returns the models warmed."""
    from .database import get_db

    warmed = []
    with app.app_context():
        db = get_db()
        if not connected(db) or not autostart_rules(db)["on_submit"]:
            return []
        models = cloud_models(db)
        if not models:
            return []
        now = time.time()
        for jid in [j for j, t in _SEEN_JOBS.items() if now - t > 3600]:
            _SEEN_JOBS.pop(jid, None)
        for mid in models:
            names = _model_names(mid, db=db)
            marks = ",".join(["%s"] * len(names))
            st = ",".join(["%s"] * len(_RUNNING))
            try:
                rows = db.execute(f"SELECT job_id, creator_id, updated_at, created_at FROM jobs WHERE LOWER(model) IN ({marks}) "  # noqa: S608
                                  f"AND status IN ({st}) ORDER BY created_at DESC LIMIT 20", (*names, *_RUNNING)).fetchall()
            except Exception as exc:  # noqa: BLE001
                logger.debug("FyreFly Cloud job scan failed: %s", exc)
                continue
            from datetime import datetime as _dt, timezone as _tz
            for r in rows or []:
                r = dict(r) if not isinstance(r, dict) else r
                if r["job_id"] in _SEEN_JOBS:
                    continue
                # Skip stale zombie jobs (>15 min untouched) so a dead job after restart never re-wakes GPUs hourly.
                ts_raw = r.get("updated_at") or r.get("created_at")
                if ts_raw:
                    try:
                        if isinstance(ts_raw, _dt):
                            ts_dt = ts_raw if ts_raw.tzinfo else ts_raw.replace(tzinfo=_tz.utc)
                        else:
                            ts_dt = _dt.fromisoformat(str(ts_raw).replace("Z", "+00:00"))
                            if ts_dt.tzinfo is None:
                                ts_dt = ts_dt.replace(tzinfo=_tz.utc)
                        if now - ts_dt.timestamp() > 900.0:
                            _SEEN_JOBS[r["job_id"]] = now
                            continue
                    except Exception:  # noqa: BLE001
                        pass
                _SEEN_JOBS[r["job_id"]] = now
                if may_autostart(db, r.get("creator_id"), mid) and prewarm(db, mid):
                    warmed.append(mid)
    return warmed


# --------------------------------------------------------------------------- loading bar (owner 2026-12-12)
def _ensure_progress_column(db) -> None:
    from .lab_accounts import _column_exists

    if not _column_exists(db, "jobs", "progress"):
        db.execute("ALTER TABLE jobs ADD COLUMN progress TEXT")
        db.commit()


def _job_progress(job_id: str, info: Optional[Dict[str, Any]], prefix: str = "FyreFly Cloud GPU", kind: str = "gpu") -> None:
    """Show the cold start on the job: {"pct", "label", "eta_s", "kind": "gpu"} in jobs.progress (sent to the browser
    with the next job update), plus a readable message. ``info`` None clears it."""
    try:
        from .database import get_db
        from .listeners import handle_job_status_update

        with _app().app_context():
            db = get_db()
            _ensure_progress_column(db)
            if info is None:
                db.execute("UPDATE jobs SET progress = NULL WHERE job_id = %s", (job_id,))
                db.commit()
                return
            p = dict(info.get("progress") or {})
            err_obj = info.get("error") if isinstance(info.get("error"), dict) else {}
            if info.get("status") == "queued" or err_obj.get("code") == "queued":
                p = {"stage": "queued", "label": f"Waiting for the model (position {info.get('position') or '?'})",
                     "pct": p.get("pct", 0)}
            p.setdefault("label", "Starting the FyreFly Cloud CPU" if kind == "cpu" else "Starting the FyreFly Cloud GPU")
            p["kind"] = kind
            db.execute("UPDATE jobs SET progress = %s WHERE job_id = %s", (json.dumps(p), job_id))
            db.commit()
            eta = p.get("eta_s")
            msg = f"{prefix}: {p['label']}" + (f" · {int(p.get('pct') or 0)} %" if p.get("pct") is not None else "") + (
                f" · about {max(1, int(eta) // 60)} min left" if eta else "")
            handle_job_status_update({"job_id": job_id, "status": "processing", "message": msg}, None)
    except Exception as exc:  # noqa: BLE001 - never break the model call over the bar
        logger.debug("FyreFly Cloud progress for %s: %s", job_id, exc)
