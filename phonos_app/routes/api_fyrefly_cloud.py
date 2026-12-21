"""FyreFly Cloud GPU: the relay's API v1 (API keys), its LAN-only admin and console, and the client connection
(roadmap tasks 56 + 57).

API v1 (``Authorization: Bearer ffc_…``; spec at /api/cloud/v1/openapi.json, docs page /api/cloud/docs):
  GET  /api/cloud/v1/hello                         service check, no key
  GET  /api/cloud/v1/account                       the key's limits, spend, scopes, account          (scope read)
  GET  /api/cloud/v1/models                        models the key may run, with their state          (scope read)
  GET  /api/cloud/v1/models/<id>/price             current price per GPU hour, expected cold start   (scope read)
  GET  /api/cloud/v1/models/<id>                   state of one model (ready / starting / error)     (scope run)
  POST /api/cloud/v1/models/<id>/warm              ask for it now (rents and prepares a GPU)          (scope run)
  ANY  /api/cloud/v1/run/<id>/<path>               forwarded to the model container when ready; 503 + Retry-After
                                                   while the GPU is starting; 202 + request id when it takes long;
                                                   cost headers X-FFC-*; Idempotency-Key; X-FFC-Client-Tag (scope run)
  GET  /api/cloud/v1/result/<request id>           the result of a long call (202 again while still running)
  GET  /api/cloud/v1/usage?from&to&group_by        the key's usage                                    (scope read)
  GET  /api/cloud/v1/requests?limit&before         the key's latest requests and overhead shares     (scope read)
Errors: ``{"status": "error", "message": …, "error": {"code": …, "message": …}}`` (codes in ffc_openapi).

Admin (Phonos admin login AND a request from the local network; never through a tunnel):
  GET  /fyrefly-cloud/console                      the console page (costs, GPUs, accounts, keys, alerts, settings)
  GET    /api/admin/fyrefly-cloud                  pool status + settings, keys, accounts, alerts, eligible models
  PUT    /api/admin/fyrefly-cloud/pool             change pool settings
  POST   /api/admin/fyrefly-cloud/pool/stop-all    off switch: no new GPUs, delete every pool VM
  GET    /api/admin/fyrefly-cloud/costs?month=     the month's cost report;  /costs.csv?month= the usage rows as CSV
  PUT    /api/admin/fyrefly-cloud/reconcile        what Nebius billed for a month (to compare with the estimate)
  GET|POST /api/admin/fyrefly-cloud/accounts       list / create;  PATCH /accounts/<id> change or archive
  POST   /api/admin/fyrefly-cloud/keys             create a key (shown once)
  PATCH  /api/admin/fyrefly-cloud/keys/<id>        change limits, scopes, networks, account, notes
  POST   /api/admin/fyrefly-cloud/keys/<id>/rotate new key with the same settings (shown once); old one has a grace period
  GET    /api/admin/fyrefly-cloud/keys/<id>/usage  the key's month by day, model and tag
  DELETE /api/admin/fyrefly-cloud/keys/<id>        revoke it
  GET    /api/admin/fyrefly-cloud/alerts;  POST /alerts/<id>/ack

Client (this Phonos uses FyreFly Cloud): /api/admin/fyrefly-cloud/connection[/usage|/limits].
"""
from __future__ import annotations

import datetime as _dt
import ipaddress
import logging
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.request
from typing import Optional

from flask import Response, jsonify, redirect, render_template, request, session

from ..app import app
from ..helpers import admin_required, get_db, login_required
from ..helpers import cloud_pool as cp
from ..helpers import ffc_ledger as led
from ..helpers import fyrefly_keys as fk
from ..helpers.security import csrf_protect

logger = logging.getLogger(__name__)
PUBLIC = "/api/cloud/v1"
ADMIN = "/api/admin/fyrefly-cloud"
MAX_BODY = 64 * 1024 * 1024
# A server that is only the relay (the VM, FYREFLY_RELAY_ONLY=1) serves the API v1, the operator console and its
# sign-in, nothing of the Phonos workbench: every other path is a 404 and "/" opens the console.
RELAY_ONLY = os.environ.get("FYREFLY_RELAY_ONLY", "").strip() == "1"
_RELAY_ONLY_PATHS = ("/api/cloud/", "/api/remote-workers/", "/api/admin/fyrefly-cloud", "/fyrefly-cloud/", "/static/", "/login", "/logout", "/favicon.ico")
RUN_TIMEOUT = 3600
IDEM_TTL = 24 * 3600
_SUBPATH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9/_.-]{0,300}$")
_TAG_RE = re.compile(r"[^A-Za-z0-9 :/_.@#=+-]")
_HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers",
        "transfer-encoding", "upgrade", "host", "content-length", "authorization", "cookie", "idempotency-key",
        "x-ffc-client-tag", "x-forwarded-for", "x-ffc-ticket", "x-ffc-no-start"}
_HTTP_CODE = {400: "bad_request", 401: "key_invalid", 402: "budget_exhausted", 403: "scope_missing", 404: "not_found",
              409: "model_unavailable", 413: "bad_request", 429: "rate_limited", 502: "upstream_error", 503: "pool_off"}


def _err(msg: str, code: int = 400, err_code: str = "", **extra):
    ec = err_code or _HTTP_CODE.get(code, "error")
    return jsonify({"status": "error", "message": msg, "error": {"code": ec, "message": msg}, **extra}), code


def _kerr(exc: "fk.KeyError_"):
    body, code = _err(str(exc), exc.http, exc.code)
    if exc.retry_after:
        body.headers["Retry-After"] = str(exc.retry_after)
    return body, code


def _audit(action: str, ref: str, **details) -> None:
    try:
        from ..helpers.audit_log import log_audit_event

        log_audit_event("admin.fyrefly_cloud", action, result="success", resource_type="fyrefly_cloud",
                        resource_id=ref, details=details or None)
    except Exception as exc:  # noqa: BLE001
        logger.warning("FyreFly Cloud audit log failed (%s %s): %s", action, ref, exc)


@app.before_request
def _relay_only_gate():
    if not RELAY_ONLY:
        return None
    path = request.path
    if path in ("/", "/dashboard"):
        return redirect("/fyrefly-cloud/console")
    if path.startswith(_RELAY_ONLY_PATHS):
        return None
    return _err("Not found.", 404, "not_found")


def _no_store(resp):
    resp.headers["Cache-Control"] = "no-store"
    return resp


# =========================================================================== public API v1
def _relay_on(db) -> bool:
    return bool(cp.settings(db)["enabled"])


def client_ip() -> str:
    """The caller's address. Behind the LAN gate (loopback socket) the gate's X-Forwarded-For names it."""
    remote = (request.remote_addr or "").replace("::ffff:", "")
    fwd = [x.strip() for x in (request.headers.get("X-Forwarded-For") or "").split(",") if x.strip()]
    if fwd and remote in ("127.0.0.1", "::1"):
        return fwd[-1]  # the gate appends the socket address it saw; anything before it is client-supplied
    return remote


def _key(db, scope: str = "read"):
    return fk.verify(db, request.headers.get("Authorization"), ip=client_ip(), scope=scope)


def _no_start() -> bool:
    """The caller may use a running GPU but not start one (the client's admin did not allow this user to)."""
    return (request.headers.get("X-FFC-No-Start") or "").strip() == "1"


def _acc(rec) -> str:
    return (rec or {}).get("account_id") or cp.DEFAULT_ACCOUNT


_CPU_LOCK = threading.Lock()
_CPU_STARTING: dict = {}  # mid -> {"started": float, "running": bool, "error": str, "failed_at": float}
_CPU_ERR_TTL_S = 20.0


def _cpu_ensure_ondemand_cfg(db, mid: str, st: dict) -> None:
    """Keep the on-demand container entry for a CPU-routed model synced with cloud_pool_settings."""
    from ..helpers import ondemand

    tid = str(st.get("cpu_target_id") or "").strip()
    if not tid:
        return
    idle = max(1, int(st.get("cpu_idle_minutes") or 10))
    timeout = max(1, int(st.get("cpu_start_timeout_min") or cp.DEFAULTS["cpu_start_timeout_min"]))
    cur = (ondemand.settings(db).get("models") or {}).get(mid) or {}
    if (cur.get("target") == tid and int(cur.get("idle_minutes") or 0) == idle
            and int(cur.get("start_timeout_min") or 0) == timeout
            and cur.get("deploy_if_missing") is True and cur.get("use_gpu") is False):
        return
    try:
        ondemand.save_settings(db, {"models": {
            mid: {"target": tid, "idle_minutes": idle, "start_timeout_min": timeout,
                  "deploy_if_missing": True, "use_gpu": False},
        }})
    except Exception as exc:  # noqa: BLE001 - worker target may not exist yet in tests
        logger.warning("FyreFly Cloud CPU: could not sync on-demand setting for %s: %s", mid, exc)


def _cpu_dep(db, mid: str, st: Optional[dict] = None) -> dict:
    from ..helpers import model_deploy as dep

    cfg = st if st is not None else cp.settings(db)
    tid = str(cfg.get("cpu_target_id") or "").strip()
    d = dep.list_deployments(db).get(mid) or {}
    if tid and d.get("target") == tid:
        return d
    return {}


def _cpu_state(db, mid: str, st: Optional[dict] = None) -> str:
    from ..helpers import model_deploy as dep, ondemand

    d = _cpu_dep(db, mid, st)
    if d.get("status") == "running" and d.get("live_state") not in ("exited", "stopped", "dead"):
        url = d.get("url") or ""
        if url and ondemand._answers(url, timeout=1.0):  # noqa: SLF001
            return "ready"
        return "starting"
    with _CPU_LOCK:
        cur = _CPU_STARTING.get(mid) or {}
        if cur.get("running"):
            return "starting"
    try:
        if dep.active_job_for(mid):
            return "starting"
    except Exception:  # noqa: BLE001
        pass
    return "cold"


def _cpu_start_async(mid: str) -> None:
    """Kick off a single debounced background ondemand.ensure_started() for a CPU-routed model."""
    now = time.time()
    with _CPU_LOCK:
        cur = _CPU_STARTING.get(mid) or {}
        if cur.get("running"):
            return
        _CPU_STARTING[mid] = {"started": now, "running": True, "error": "", "failed_at": 0.0}
    if app.config.get("TESTING"):
        return

    def _run() -> None:
        from ..helpers import ondemand

        try:
            with app.app_context():
                d = get_db()
                ondemand.ensure_started(app, d, mid)
            with _CPU_LOCK:
                _CPU_STARTING.pop(mid, None)
        except Exception as exc:  # noqa: BLE001
            logger.warning("FyreFly Cloud CPU: starting %s failed: %s", mid, exc)
            with _CPU_LOCK:
                _CPU_STARTING[mid] = {"started": now, "running": False, "error": str(exc)[:400],
                                      "failed_at": time.time()}

    threading.Thread(target=_run, daemon=True, name=f"ffc-cpu-start-{mid}").start()


def _cpu_want(db, mid: str, st: dict, rec=None) -> dict:
    """Route a CPU-designated model to the configured on-demand CPU worker (never rents a Nebius GPU)."""
    from ..helpers import ondemand

    ok = cp.eligible(db, mid)
    if not ok["ok"]:
        return {"state": "error", "compute": "cpu", "error": ok["reason"]}
    _cpu_ensure_ondemand_cfg(db, mid, st)
    d = _cpu_dep(db, mid, st)
    url = d.get("url") or ""
    if d.get("status") == "running" and d.get("live_state") not in ("exited", "stopped", "dead") and url:
        answering = ondemand._answers(url, timeout=2.0)  # noqa: SLF001
        if not answering:
            try:
                from ..helpers import remote_links

                remote_links.ensure(db)
            except Exception:  # noqa: BLE001
                pass
            answering = ondemand._answers(url, timeout=2.0)  # noqa: SLF001
        if answering:
            with _CPU_LOCK:
                _CPU_STARTING.pop(mid, None)
            ondemand.note(db, mid, "ready")
            return {"state": "ready", "url": url, "compute": "cpu",
                    "vm": {"id": "", "region": "fyrefly-cpu", "gpu": "CPU", "price_per_hour": 0.0}}
    if _no_start():
        return {"state": "not_running", "compute": "cpu",
                "error": "No FyreFly Cloud CPU container is running for this model, and you may not start one."}
    with _CPU_LOCK:
        cur = dict(_CPU_STARTING.get(mid) or {})
    if cur.get("error") and not cur.get("running") and (time.time() - float(cur.get("failed_at") or 0)) < _CPU_ERR_TTL_S:
        return {"state": "error", "compute": "cpu", "error": cur["error"]}
    _cpu_start_async(mid)
    return {"state": "starting", "stage": "starting_cpu", "compute": "cpu",
            "progress": {"stage": "starting_cpu", "label": "Starting FyreFly Cloud CPU model",
                         "pct": 35, "eta_s": 15}}


def _want(db, mid: str, rec=None):
    """Route to FyreFly Cloud CPU worker for CPU-designated models, else Nebius GPU pool for the key's account."""
    st = cp.settings(db)
    if cp.is_cpu_model(db, mid, st):
        return _cpu_want(db, mid, st, rec)
    acc = _acc(rec)
    if not _no_start():
        r = cp.request_model(db, mid, acc)
    else:
        r = cp.peek_model(db, mid, acc)
        if r["state"] == "ready":
            cp.request_model(db, mid, acc)  # keeps the running GPU wanted while it is used
        elif r["state"] == "cold":
            r = {"state": "not_running", "error": "No GPU is running for this model, and you may not start one. "
                                                  "Ask your Phonos admin, or try again during the warm hours."}
    if isinstance(r, dict):
        r.setdefault("compute", "gpu")
    return r


def _request(db, mid: str, scope: str = "run", *, record_demand: bool = True):
    """Key, model, budget and rate checks for a call that may rent or use a GPU."""
    try:
        rec = _key(db, scope)
        fk.check_model(rec, mid)
        fk.check_budget(rec, db)
        fk.check_rate(rec)
    except fk.KeyError_ as exc:
        return None, _kerr(exc)
    from ..helpers import ffc_verified

    if not ffc_verified.runnable(db, mid):
        return None, _err("This model is not verified on FyreFly Cloud yet, so it is not offered. "
                          "An admin can open a trial to verify it.", 409, "not_verified")
    if not _relay_on(db) and not cp.is_cpu_model(db, mid):
        return None, _err("The FyreFly Cloud GPU pool is switched off right now.", 503, "pool_off")
    if record_demand:
        try:
            led.record_demand(db, mid, rec["id"])
        except Exception as exc:  # noqa: BLE001
            logger.warning("FyreFly Cloud: demand record failed: %s", exc)
    return rec, None


@app.route(f"{PUBLIC}/healthz", methods=["GET"])
def api_cloud_healthz():
    """Is the pool actually able to serve? Probes every model URL; no key needed, no secrets (LAN gate only)."""
    from ..helpers import cloud_health

    g = _lan_guard()
    if g is not None:
        return g
    db = get_db()
    report = cloud_health.check(db)
    resp = jsonify({"status": "success" if report["ok"] else "degraded", **report})
    resp.status_code = 200 if report["ok"] else 503
    return resp


@app.route(f"{PUBLIC}/hello", methods=["GET"])
def api_cloud_hello():
    db = get_db()
    from ..version import APP_VERSION

    return jsonify({"service": "fyrefly-cloud", "api": 1, "version": APP_VERSION, "pool": _relay_on(db),
                    "openapi": f"{PUBLIC}/openapi.json", "docs": "/api/cloud/docs"})


@app.route(f"{PUBLIC}/openapi.json", methods=["GET"])
def api_cloud_openapi():
    from ..helpers import ffc_openapi
    from ..version import APP_VERSION

    return jsonify(ffc_openapi.spec(APP_VERSION))


@app.route("/api/cloud/docs", methods=["GET"])
def api_cloud_docs():
    from ..helpers import ffc_openapi
    from ..version import APP_VERSION

    return render_template("fyrefly_cloud_docs.html", spec=ffc_openapi.spec(APP_VERSION),
                           errors=ffc_openapi.ERROR_CODES)


@app.route(f"{PUBLIC}/account", methods=["GET"])
def api_cloud_account():
    db = get_db()
    try:
        rec = _key(db, "read")
    except fk.KeyError_ as exc:
        return _kerr(exc)
    st = cp.settings(db)
    pub = fk.public(rec, db)
    for internal in ("notes", "replaced_by"):
        pub.pop(internal, None)
    acc = led.get_account(db, rec.get("account_id") or led.DEFAULT_ACCOUNT) or {}
    account = {"name": acc.get("name"), "monthly_budget_usd": float(acc.get("monthly_budget_usd") or 0),
               "month_spent_usd": led.account_month_spend(db, acc["id"]) if acc else 0.0}
    return _no_store(jsonify({"status": "success", "key": pub, "account": account, "pool": st["enabled"],
                              "max_price_per_hour": round(st["max_price_per_hour"] * led.markup_factor(db, acc.get("id")), 4),
                              "idle_minutes": st["idle_minutes"],
                              "idle_action": st.get("idle_action", "stop"),
                              "max_request_minutes": fk.max_request_seconds(rec, st.get("max_request_minutes")) // 60}))


@app.route(f"{PUBLIC}/models", methods=["GET"])
def api_cloud_models():
    db = get_db()
    try:
        rec = _key(db, "read")
    except fk.KeyError_ as exc:
        return _kerr(exc)
    from ..helpers.model_catalog import CATALOG_BY_ID

    st = cp.settings(db)
    allowed = rec.get("allowed_models") or []
    out = []
    for mid in cp.listed_models(db):  # verified models only (ffc_verified); the rest is not offered at all
        if allowed and mid not in allowed:
            continue
        m = CATALOG_BY_ID.get(mid) or {}
        is_cpu = cp.is_cpu_model(db, mid, st)
        item = {"id": mid, "name": m.get("name"), "api_path": m.get("api_path"),
                "min_vram_gb": 0 if is_cpu else m.get("min_vram_gb"),
                "compute": "cpu" if is_cpu else "gpu",
                "label": "FyreFly Cloud CPU" if is_cpu else "FyreFly Cloud GPU",
                "state": _model_state(db, mid, rec), "parked": _model_parked(db, mid, rec)}
        if is_cpu:
            item["price_per_hour"] = 0.0
        out.append(item)
    return jsonify({"status": "success", "models": out, "pool": _relay_on(db)})


def _model_state(db, mid: str, rec=None) -> str:
    if cp.is_cpu_model(db, mid):
        return _cpu_state(db, mid)
    for vm in cp.vms(db).values():
        if vm.get("state") in ("stopped", "stopping", "deleting", "failed", "gone"):
            continue
        if mid in (vm.get("models") or []) and cp.vm_account(vm) == _acc(rec):
            return "ready" if vm.get("state") == "ready" and cp.vm_url(db, vm, mid) else "starting"
    return "cold"


def _model_parked(db, mid: str, rec=None) -> bool:
    if cp.is_cpu_model(db, mid):
        return False
    return any(
        vm.get("state") == "stopped" and mid in (vm.get("cached_models") or []) and cp.vm_account(vm) == _acc(rec)
        for vm in cp.vms(db).values()
    )


@app.route(f"{PUBLIC}/models/<mid>/price", methods=["GET"])
def api_cloud_model_price(mid: str):
    db = get_db()
    try:
        rec = _key(db, "read")
        fk.check_model(rec, mid)
    except fk.KeyError_ as exc:
        return _kerr(exc)
    ok = cp.eligible(db, mid)
    if not ok["ok"]:
        return _err(ok["reason"], 404, "not_found")
    st = cp.settings(db)
    if cp.is_cpu_model(db, mid, st):
        return jsonify({"status": "success", "model": mid, "compute": "cpu", "label": "FyreFly Cloud CPU",
                        "state": _cpu_state(db, mid, st), "parked": False,
                        "price_per_hour": 0.0, "gpu": "CPU", "region": "fyrefly-cpu",
                        "source": "FyreFly Cloud CPU (on-demand)",
                        "cold_start_s": 0 if _cpu_state(db, mid, st) == "ready" else 10,
                        "idle_minutes": int(st.get("cpu_idle_minutes") or 10),
                        "idle_action": "stop",
                        "note": "Runs on FyreFly Cloud CPU (on-demand container, stopped when idle; no GPU charge)."})
    factor = led.markup_factor(db, rec.get("account_id"))
    running = next((v for v in cp.vms(db).values() if mid in (v.get("models") or []) and v.get("state") == "ready"
                    and cp.vm_account(v) == _acc(rec)), None)
    parked = None if running else next(
        (v for v in cp.vms(db).values() if v.get("state") == "stopped" and mid in (v.get("cached_models") or [])
         and cp.vm_account(v) == _acc(rec)), None)
    try:
        offers = cp.offers_preview(db, mid)
    except Exception as exc:  # noqa: BLE001 - the price feed may be down
        logger.warning("FyreFly Cloud: price preview failed: %s", exc)
        offers = []
    best = offers[0] if offers else None
    parked_offer = (next((o for o in offers if o.get("region") == parked.get("region")
                          and o.get("platform") == parked.get("platform")), None)
                    if parked else None)
    src = running or parked_offer or parked or best
    source = ("running GPU" if running else "parked GPU (fast wake)" if parked
              else ("cheapest offer now" if best else "no offer"))
    cold_s = 0 if running else (45 if parked else led.cold_start_estimate(db, mid))
    return jsonify({"status": "success", "model": mid, "compute": "gpu", "label": "FyreFly Cloud GPU",
                    "state": _model_state(db, mid, rec),
                    "parked": bool(parked),
                    "price_per_hour": round(float(src["price_per_hour"]) * factor, 4) if src else None,
                    "gpu": (src or {}).get("gpu"), "region": (src or {}).get("region"),
                    "source": source,
                    "cold_start_s": cold_s,
                    "idle_minutes": st["idle_minutes"],
                    "idle_action": st.get("idle_action", "stop"),
                    "note": "Charged per GPU second; start-up and idle time of a GPU is shared among the keys that used it."})


@app.route(f"{PUBLIC}/models/<mid>/hold", methods=["PUT", "DELETE"])
def api_cloud_model_hold(mid: str):
    """Keep this model's GPU N minutes after its last use (a client's "deployed" model); DELETE ends it.
    Never starts a GPU by itself. Billing stays GPU time (the extra idle time is shared overhead)."""
    db = get_db()
    try:
        rec = _key(db, "run")
        fk.check_model(rec, mid)
    except fk.KeyError_ as exc:
        return _kerr(exc)
    st = cp.settings(db)
    if cp.is_cpu_model(db, mid, st):
        if request.method == "DELETE":
            return jsonify({"status": "success", "released": True, "compute": "cpu"})
        return jsonify({"status": "success", "compute": "cpu",
                        "keep_minutes": int(st.get("cpu_idle_minutes") or 10),
                        "max_keep_minutes": st.get("max_keep_minutes")})
    if request.method == "DELETE":
        return jsonify({"status": "success", "released": cp.release_hold(db, mid, rec["id"], _acc(rec))})
    try:
        h = cp.set_hold(db, mid, rec["id"], (request.get_json(silent=True) or {}).get("keep_minutes"), _acc(rec))
    except ValueError as exc:
        return _err(str(exc), 400)
    led.record_demand(db, mid, rec["id"])  # a holding key shares the GPU's idle time if nobody runs anything
    return jsonify({"status": "success", "keep_minutes": h["idle_minutes"],
                    "max_keep_minutes": cp.settings(db).get("max_keep_minutes")})


@app.route(f"{PUBLIC}/models/<mid>", methods=["GET"])
@app.route(f"{PUBLIC}/models/<mid>/warm", methods=["POST"])
def api_cloud_model_state(mid: str):
    db = get_db()
    rec, err = _request(db, mid)
    if err:
        return err
    keep = (request.get_json(silent=True) or {}).get("keep_minutes") if request.method == "POST" else None
    if keep is not None and not _no_start() and not cp.is_cpu_model(db, mid):
        try:
            cp.set_hold(db, mid, rec["id"], keep, _acc(rec))
        except ValueError as exc:
            return _err(str(exc), 400)
    r = _want(db, mid, rec)
    code = 200 if r["state"] in ("ready", "starting") else 409
    r.pop("url", None)  # the container address is the relay's business
    if code == 200:
        return jsonify({"status": "success", **r})
    return _err(r.get("error") or "The model is not available.", 409,
                "gpu_not_running" if r["state"] == "not_running" else "model_unavailable", state=r["state"])


@app.route(f"{PUBLIC}/usage", methods=["GET"])
def api_cloud_usage():
    db = get_db()
    try:
        rec = _key(db, "read")
    except fk.KeyError_ as exc:
        return _kerr(exc)
    today = led.day_of(time.time())
    first = request.args.get("from") or today[:8] + "01"
    last = request.args.get("to") or today
    try:
        for d in (first, last):
            _dt.date.fromisoformat(d)
        if first > last or (_dt.date.fromisoformat(last) - _dt.date.fromisoformat(first)).days > 400:
            raise ValueError
        groups = led.usage_summary(db, key_id=rec["id"], first=first, last=last,
                                   group_by=request.args.get("group_by") or "day")
    except ValueError as exc:
        return _err(str(exc) if "group_by" in str(exc) else "from/to must be dates (YYYY-MM-DD), at most 400 days apart.",
                    400, "bad_request")
    total = {"requests": sum(g["requests"] for g in groups), "gpu_seconds": round(sum(g["gpu_seconds"] for g in groups), 1),
             "cost_usd": round(sum(g["billed_usd"] for g in groups), 6)}
    for g in groups:
        g["cost_usd"] = g.pop("billed_usd")  # the caller sees what it is charged, not our Nebius cost
    return _no_store(jsonify({"status": "success", "from": first, "to": last, "total": total, "groups": groups}))


@app.route(f"{PUBLIC}/requests", methods=["GET"])
def api_cloud_requests():
    db = get_db()
    try:
        rec = _key(db, "read")
        limit = max(1, min(500, int(request.args.get("limit") or 50)))
        before = float(request.args.get("before")) if request.args.get("before") else None
    except fk.KeyError_ as exc:
        return _kerr(exc)
    except ValueError:
        return _err("limit and before must be numbers.", 400, "bad_request")
    rows = led.usage_rows(db, key_id=rec["id"], limit=limit, before=before)
    out = [{"id": r["id"], "kind": r["kind"], "model": r.get("model"), "started": r.get("started"),
            "ended": r.get("ended"), "gpu_seconds": r.get("gpu_seconds"), "cost_usd": r.get("billed_usd"),
            "status": r.get("status"), "client_tag": r.get("client_tag") or ""} for r in rows]
    return _no_store(jsonify({"status": "success", "requests": out,
                              "next_before": out[-1]["ended"] if len(out) == limit else None}))


# Long model calls: Cloudflare ends a proxied response after ~100 s, so a call that is not done within WAIT_S
# answers 202 + a request id, and the caller fetches the result from /result/<id> (long-polling, WAIT_S each).
WAIT_S = 50
RESULT_TTL = 3600
MAX_RESULT_BYTES = 256 * 1024 * 1024
_RESULTS: dict = {}
_RESULTS_LOCK = threading.Lock()
_IDEM: dict = {}  # (key id, Idempotency-Key) -> (request id, created)
# Fair queue per model (task 57 round 3): at most max_parallel_per_model requests run at once; the rest wait, and the
# next slot goes to the caller (client tag) served least recently, so one tester's batch cannot starve the others.
# Callers identify a waiting request with X-FFC-Ticket (the Phonos forwarder sends one per request and keeps it
# across its retries); a ticket not seen for TICKET_TTL is dropped.
_QUEUE: dict = {}
_QUEUE_LOCK = threading.Lock()
TICKET_TTL = 90
_TICKET_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


def _queue_try(mid: str, ticket: str, tag: str, slots: int) -> tuple:
    """(granted, position). Position 0 = granted."""
    now = time.time()
    with _QUEUE_LOCK:
        q = _QUEUE.setdefault(mid, {"running": 0, "waiting": {}, "served": {}})
        q["waiting"] = {t: w for t, w in q["waiting"].items() if now - w["last"] < TICKET_TTL}
        if ticket:
            w = q["waiting"].setdefault(ticket, {"tag": tag, "first": now, "last": now})
            w["last"] = now
        order = sorted(q["waiting"].items(), key=lambda kv: (q["served"].get(kv[1]["tag"], 0.0), kv[1]["first"]))
        pos = next((i for i, (t, _) in enumerate(order) if t == ticket), None) if ticket else len(order)
        free = slots - q["running"]
        if free > 0 and (pos is not None and pos < free) and (ticket or not order):
            q["running"] += 1
            q["waiting"].pop(ticket, None)
            q["served"][tag] = now
            return True, 0
        return False, (pos if pos is not None else len(order)) + 1


def _queue_done(mid: str) -> None:
    with _QUEUE_LOCK:
        q = _QUEUE.get(mid)
        if q:
            q["running"] = max(0, q["running"] - 1)


def queue_status() -> dict:
    with _QUEUE_LOCK:
        return {m: {"running": q["running"], "waiting": len(q["waiting"]),
                    "tags_waiting": sorted({w["tag"] or "-" for w in q["waiting"].values()})} for m, q in _QUEUE.items()}


def _gc_results() -> None:
    now = time.time()
    with _RESULTS_LOCK:
        for rid in [
            r for r, v in _RESULTS.items()
            if (v.get("done") and now - float(v.get("finished_at") or v["created"]) > RESULT_TTL)
            or (not v.get("done") and now - v["created"] > max(RESULT_TTL, float(v.get("limit_s") or 0) + 600))
        ]:
            _RESULTS.pop(rid, None)
        for k in [k for k, v in _IDEM.items() if now - v[1] > IDEM_TTL]:
            _IDEM.pop(k, None)


def _upstream_call(rid: str, kid: str, mid: str, target: str, method: str, headers: dict, body, price: float,
                   lease: str = "", vm_session: str = "", region: str = "", tag: str = "",
                   limit_s: float = RUN_TIMEOUT, qkey: str = "", is_cpu: bool = False) -> None:
    import json as _json
    import socket

    entry = _RESULTS[rid]
    started = time.time()
    status = 502
    q_slot = qkey or mid
    upstream_connected = False
    try:
        resp = None
        for _up_try in range(2):
            try:
                # the socket timeout covers the wait for the model's answer: the admin's max execution time (task 57)
                resp = urllib.request.urlopen(urllib.request.Request(target, data=body, method=method, headers=headers),
                                              timeout=limit_s)
                upstream_connected = True
                status = resp.status
                break
            except urllib.error.HTTPError as exc:
                upstream_connected = True
                resp, status = exc, exc.code
                break
            except urllib.error.URLError as exc:
                is_local_refused = (
                    _up_try == 0
                    and target.startswith("http://127.0.0.1:")
                    and (time.time() - started) < 2.0
                    and "Connection refused" in str(exc)
                )
                if not is_local_refused:
                    raise
                logger.info("FyreFly Cloud: local tunnel refused for %s (%s); healing forwarders and retrying once", mid, exc)
                try:
                    with app.app_context():
                        d_heal = get_db()
                        if is_cpu:
                            from ..helpers import remote_links

                            remote_links.ensure(d_heal)
                        else:
                            acc_id = _acc(entry["rec"])
                            with cp._LOCK:  # noqa: SLF001
                                all_vms = cp.vms(d_heal)
                                healed_any = False
                                for v in all_vms.values():
                                    if mid in (v.get("models") or []) and v.get("state") == "ready" and cp.vm_account(v) == acc_id:
                                        if cp._heal_forwards(d_heal, v):  # noqa: SLF001
                                            healed_any = True
                                        new_url = (v.get("urls") or {}).get(mid)
                                        if new_url:
                                            nb = new_url.split("/", 3)
                                            old_tail = target.split("/", 3)[3] if len(target.split("/", 3)) > 3 else ""
                                            target = f"{nb[0]}//{nb[2]}/{old_tail}"
                                if healed_any:
                                    cp._save_vms(d_heal, all_vms)  # noqa: SLF001
                except Exception:  # noqa: BLE001
                    pass
                time.sleep(2.0)
        data = resp.read(MAX_RESULT_BYTES)
        out_headers = {k: v for k, v in resp.headers.items() if k.lower() not in _HOP}
        resp.close()
        entry.update(status=status, headers=out_headers, body=data)
    except (socket.timeout, TimeoutError) as exc:
        status = 504
        msg = (f"The request ran longer than the allowed {int(limit_s // 60)} minutes and was stopped "
               "(max execution time set by the FyreFly admin).")
        entry.update(status=504, headers={"Content-Type": "application/json"}, body=_json.dumps(
            {"status": "error", "message": msg, "error": {"code": "execution_time_exceeded", "message": msg}}).encode())
        logger.warning("FyreFly Cloud: request %s for %s cut off after %ss: %s", rid, mid, int(limit_s), exc)
    except urllib.error.URLError as exc:
        if isinstance(getattr(exc, "reason", None), (socket.timeout, TimeoutError)):
            status = 504
            msg = f"The request ran longer than the allowed {int(limit_s // 60)} minutes and was stopped."
            entry.update(status=504, headers={"Content-Type": "application/json"}, body=_json.dumps(
                {"status": "error", "message": msg, "error": {"code": "execution_time_exceeded", "message": msg}}).encode())
        else:
            status = 502
            msg = f"The model did not answer: {exc}"
            entry.update(status=502, headers={"Content-Type": "application/json"}, body=_json.dumps(
                {"status": "error", "message": msg, "error": {"code": "upstream_error", "message": msg}}).encode())
    except Exception as exc:  # noqa: BLE001
        status = 502
        msg = f"The model did not answer: {exc}"
        entry.update(status=502, headers={"Content-Type": "application/json"}, body=_json.dumps(
            {"status": "error", "message": msg, "error": {"code": "upstream_error", "message": msg}}).encode())
    finally:
        ended = time.time()
        no_upstream_work = (status == 502 and not upstream_connected)
        booked = {"gpu_seconds": 0.0 if no_upstream_work else round(ended - started, 3), "billed_usd": 0.0}
        try:
            with app.app_context():
                d2 = get_db()
                try:
                    if is_cpu:
                        from ..helpers import ondemand

                        ondemand.note(d2, mid, "end", lease_id=lease or None)
                    else:
                        cp.job_finished(d2, mid, lease or None, _acc(entry["rec"]))
                except Exception as exc:  # noqa: BLE001
                    logger.exception("FyreFly Cloud: job_finished failed for %s: %s", rid, exc)
                if not no_upstream_work:
                    try:
                        booked = led.record_run(d2, rid=rid, key=entry["rec"], model=mid, vm_session=vm_session or None,
                                                started=started, ended=ended, price_per_hour=price, status=status, client_tag=tag)
                        fk.add_spend(d2, kid, booked["billed_usd"], count=True)
                        led.check_key_alerts(d2, kid)
                    except Exception as exc:  # noqa: BLE001 - never lose the answer over bookkeeping
                        logger.exception("FyreFly Cloud: booking request %s failed: %s", rid, exc)
                        try:
                            d2.rollback()
                        except Exception:  # noqa: BLE001
                            pass
        except Exception as exc:  # noqa: BLE001
            logger.exception("FyreFly Cloud: cleanup app_context failed for %s: %s", rid, exc)
        hdr_update = {
            "X-FFC-Request-Id": rid, "X-FFC-Cost-USD": f"{booked['billed_usd']:.6f}",
            "X-FFC-GPU-Seconds": f"{booked['gpu_seconds']:.3f}", "X-FFC-Model": mid, "X-FFC-Region": region or "",
            "X-FFC-Compute": "cpu" if is_cpu else "gpu",
        }
        if no_upstream_work:
            hdr_update["X-FFC-Retryable"] = "1"
        entry.setdefault("headers", {}).update(hdr_update)
        if status == 502:
            if (no_upstream_work or float(booked.get("gpu_seconds") or 0) < 1.0) and entry.get("idem_key"):
                with _RESULTS_LOCK:
                    _IDEM.pop((kid, entry["idem_key"]), None)
            if not is_cpu:
                try:
                    cp.nudge(app)  # inspect VM state right away (spot preemption or reboot recovery)
                except Exception:  # noqa: BLE001
                    pass
        entry["finished_at"] = ended
        entry["done"] = True
        entry["event"].set()
        fk.release(entry["rec"])
        _queue_done(q_slot)


def _wait_entry(entry: dict, timeout_s: float) -> None:
    """Wait for ``entry['done']`` without freezing an unpatched eventlet HTTP hub.

    When Flask-SocketIO runs in ``eventlet`` mode without ``eventlet.monkey_patch()``,
    stdlib ``threading.Event.wait(50)`` blocks the entire OS event loop for 50 seconds,
    starving concurrent result polls, health checks, and large response streams.
    Yield cooperatively via ``socketio.sleep`` in that case.
    """
    if entry.get("done"):
        return
    try:
        from ..app import socketio as _sio
        is_eventlet = getattr(_sio, "async_mode", "") == "eventlet"
    except Exception:  # noqa: BLE001
        _sio = None
        is_eventlet = False
    if not is_eventlet:
        entry["event"].wait(timeout_s)
        return
    deadline = time.monotonic() + float(timeout_s)
    while not entry.get("done"):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        _sio.sleep(min(0.25, remaining))


def _answer(rid: str):
    """The stored response once done (and forget it), else 202 with the id to poll."""
    entry = _RESULTS.get(rid)
    if entry is None:
        return _err("Unknown or expired request id.", 404, "not_found")
    _wait_entry(entry, WAIT_S)
    if not entry.get("done"):
        resp = jsonify({"status": "running", "request_id": rid, "retry_after": 2})
        resp.status_code = 202
        resp.headers["X-FFC-Request-Id"] = rid
        return resp
    if not entry.get("idem"):
        with _RESULTS_LOCK:
            _RESULTS.pop(rid, None)
    return Response(entry["body"], status=entry["status"], headers=entry["headers"])


@app.route(f"{PUBLIC}/run/<mid>/<path:sub>", methods=["GET", "POST", "PUT"])
def api_cloud_run(mid: str, sub: str):
    db = get_db()
    if not _SUBPATH_RE.match(sub) or ".." in sub:
        return _err("Bad model path.", 400)
    is_probe = request.method == "GET" and (sub.startswith("v1/health") or sub in ("v1/info", "info"))
    rec, err = _request(db, mid, record_demand=not is_probe)
    if err:
        return err
    if (request.content_length or 0) > MAX_BODY:
        return _err("Request body too large.", 413)
    if is_probe:
        return _status_probe(db, mid, sub, rec)
    idem = (request.headers.get("Idempotency-Key") or "").strip()[:128]
    if idem:
        _gc_results()
        with _RESULTS_LOCK:
            hit = _IDEM.get((rec["id"], idem))
            hit_rid = hit[0] if (hit and hit[0] in _RESULTS) else None
        if hit_rid:
            return _answer(hit_rid)
    r = _want(db, mid, rec)
    is_cpu = r.get("compute") == "cpu"
    if r["state"] == "not_running":
        return _err(r["error"], 409, "gpu_not_running")
    if r["state"] == "starting":
        retry_after = 3 if is_cpu else 10
        what = "FyreFly Cloud CPU" if is_cpu else "GPU"
        resp = jsonify({"status": "starting", "stage": r.get("stage"), "retry_after": retry_after,
                        "compute": "cpu" if is_cpu else "gpu", "progress": r.get("progress"),
                        "error": {"code": "model_starting", "message": f"{what} {r.get('stage') or 'starting'}; retry."}})
        resp.status_code = 503
        resp.headers["Retry-After"] = str(retry_after)
        return resp
    if r["state"] != "ready":
        return _err(r.get("error") or "The model is not available.", 409, "model_unavailable")
    tag = _TAG_RE.sub("", request.headers.get("X-FFC-Client-Tag") or "")[:64]
    ticket = request.headers.get("X-FFC-Ticket") or ""
    ticket = ticket if _TICKET_RE.match(ticket) else (f"idem-{rec['id']}-{idem}" if idem else "")
    qkey = f"cpu:{mid}" if is_cpu else cp.sk(_acc(rec), mid)
    granted, pos = _queue_try(qkey, ticket, tag or rec["id"], int(cp.settings(db).get("max_parallel_per_model") or 1))
    if not granted:
        resp = jsonify({"status": "queued", "position": pos, "retry_after": 5,
                        "error": {"code": "queued", "message": f"Waiting for the model, position {pos}."}})
        resp.status_code = 503
        resp.headers["Retry-After"] = "5"
        return resp
    try:
        fk.acquire(rec)
    except fk.KeyError_ as exc:
        _queue_done(qkey)
        return _kerr(exc)
    rid = ""
    lease = ""
    started_thread = False
    try:
        _gc_results()
        base = r["url"].split("/", 3)
        qs = request.query_string.decode("utf-8", errors="replace") if request.query_string else ""
        target = f"{base[0]}//{base[2]}/{sub}" + (f"?{qs}" if qs else "")
        headers = {k: v for k, v in request.headers.items() if k.lower() not in _HOP}
        body = request.get_data() if request.method in ("POST", "PUT") else None
        if body is not None and len(body) > MAX_BODY:
            return _err("Request body too large.", 413)
        vm = r.get("vm") or {}
        price = 0.0 if is_cpu else float(vm.get("price_per_hour") or 0)
        limit_s = fk.max_request_seconds(rec, cp.settings(db).get("max_request_minutes"))
        rid = secrets.token_urlsafe(18)
        with _RESULTS_LOCK:
            if idem:
                hit = _IDEM.get((rec["id"], idem))
                if hit and hit[0] in _RESULTS:
                    return _answer(hit[0])
                _IDEM[(rec["id"], idem)] = (rid, time.time())
            _RESULTS[rid] = {"created": time.time(), "kid": rec["id"], "event": threading.Event(), "done": False,
                             "rec": rec, "idem": bool(idem), "idem_key": idem, "limit_s": limit_s}
        if is_cpu:
            from ..helpers import ondemand

            lease = ondemand.note(db, mid, "start") or ""
        else:
            lease = cp.job_started(db, mid, max_s=limit_s, account_id=_acc(rec))
        threading.Thread(target=_upstream_call, args=(rid, rec["id"], mid, target, request.method, headers, body, price,
                                                      lease, vm.get("id") or "", vm.get("region") or "", tag, limit_s, qkey),
                         kwargs={"is_cpu": is_cpu},
                         daemon=True, name=f"ffc-run-{mid}").start()
        started_thread = True
        return _answer(rid)
    finally:
        if not started_thread:
            if lease:
                try:
                    if is_cpu:
                        from ..helpers import ondemand

                        ondemand.note(db, mid, "end", lease_id=lease)
                    else:
                        cp.job_finished(db, mid, lease, _acc(rec))
                except Exception:  # noqa: BLE001
                    pass
            if rid:
                with _RESULTS_LOCK:
                    _RESULTS.pop(rid, None)
                    if idem and (_IDEM.get((rec["id"], idem)) or (None,))[0] == rid:
                        _IDEM.pop((rec["id"], idem), None)
            fk.release(rec)
            _queue_done(qkey)


def _status_probe(db, mid: str, sub: str, rec=None):
    """Health / info checks (status pages poll them): answered from the current state, without recording
    demand or a job, so an open status page never rents a GPU or keeps an idle one alive."""
    st = cp.settings(db)
    if cp.is_cpu_model(db, mid, st):
        d = _cpu_dep(db, mid, st)
        url = d.get("url") or ""
        if d.get("status") == "running" and d.get("live_state") not in ("exited", "stopped", "dead") and url:
            base = url.split("/", 3)
            try:
                with urllib.request.urlopen(f"{base[0]}//{base[2]}/{sub}", timeout=8) as up:
                    return Response(up.read(65536), status=up.status,
                                    headers={"Content-Type": up.headers.get("Content-Type", "application/json")})
            except urllib.error.HTTPError as exc:
                return Response(exc.read(65536), status=exc.code,
                                headers={"Content-Type": exc.headers.get("Content-Type", "application/json")})
            except Exception:  # noqa: BLE001
                pass
        cstate = _cpu_state(db, mid, st)
        if cstate == "starting":
            detail = "FyreFly Cloud CPU: starting container (a few seconds)."
            stage = "starting"
        else:
            detail = "FyreFly Cloud CPU: idle; the next job starts the container automatically (~5–15 seconds)."
            stage = "cold"
        resp = jsonify({"status": "loading", "stage": stage, "compute": "cpu",
                        "progress": {"detail": detail}, "cloud": True})
        resp.status_code = 503
        return resp
    vm = next((v for v in cp.vms(db).values() if mid in (v.get("models") or []) and cp.vm_account(v) == _acc(rec)), None)
    url = cp.vm_url(db, vm, mid) if vm else None
    if vm and vm.get("state") == "ready" and url:
        base = url.split("/", 3)
        try:
            with urllib.request.urlopen(f"{base[0]}//{base[2]}/{sub}", timeout=8) as up:
                return Response(up.read(65536), status=up.status,
                                headers={"Content-Type": up.headers.get("Content-Type", "application/json")})
        except urllib.error.HTTPError as exc:
            return Response(exc.read(65536), status=exc.code,
                            headers={"Content-Type": exc.headers.get("Content-Type", "application/json")})
        except Exception:  # noqa: BLE001
            pass
    if vm:
        stage = {"booting": "starting the GPU", "setting_up": "setting up the GPU", "ready": "loading the model"}.get(
            vm.get("state"), vm.get("state") or "starting")
        detail = f"FyreFly Cloud GPU ({vm.get('gpu')}, {vm.get('region')}): {stage}."
    else:
        stage = "cold"
        detail = "FyreFly Cloud GPU: no GPU running; the next job starts one (a few minutes)."
    resp = jsonify({"status": "loading", "stage": stage, "progress": {"detail": detail}, "cloud": True})
    resp.status_code = 503
    return resp


@app.route(f"{PUBLIC}/result/<rid>", methods=["GET"])
def api_cloud_result(rid: str):
    db = get_db()
    try:
        rec = _key(db, "run")
    except fk.KeyError_ as exc:
        return _kerr(exc)
    entry = _RESULTS.get(rid)
    if entry is None or entry.get("kid") != rec["id"]:
        return _err("Unknown or expired request id.", 404, "not_found")  # a key only sees its own results
    return _answer(rid)


# =========================================================================== LAN-only admin
_LAN_NETS = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8",
                                                 "169.254.0.0/16", "::1/128", "fc00::/7", "fe80::/10")]


def _private(addr: str) -> bool:
    """Home/office network or this machine. Explicit ranges: ``is_private`` also counts documentation ranges."""
    try:
        ip = ipaddress.ip_address((addr or "").strip().replace("::ffff:", ""))
    except ValueError:
        return False
    return any(ip in n for n in _LAN_NETS if n.version == ip.version)


def lan_request() -> bool:
    """True only for a request from the local network that did not come through the public tunnel."""
    if os.environ.get("FYREFLY_CLOUD_ADMIN_ANYWHERE") == "1":  # development only
        return True
    if request.headers.get("CF-Connecting-IP") or request.headers.get("CF-Ray") or request.headers.get("Cf-Warp-Tag-Id"):
        return False  # arrived through Cloudflare: public, whatever the socket address says
    fwd = [x.strip() for x in (request.headers.get("X-Forwarded-For") or "").split(",") if x.strip()]
    if any(not _private(x) for x in fwd):
        return False
    return _private(request.remote_addr or "")


def _lan_guard():
    if not lan_request():
        return _err("FyreFly Cloud administration is only available from the local network.", 403, "lan_only")
    return None


def _actor() -> str:
    who = str(session.get("username") or session.get("user_id") or "")
    if not who and lan_admin_open():
        # client_ip() trusts the gate's X-Forwarded-For, which a local caller can set: log the socket too
        return f"lan:{client_ip()}@{(request.remote_addr or '').replace('::ffff:', '')}"
    return who


# Owner decision 2026-12-19: on the relay (FYREFLY_RELAY_ONLY=1) the operator console and its API need no login
# when the request comes from the local network (LAN gate :8448 or loopback). Writes still need the CSRF token of
# the console page (session cookie), so another web page cannot change the pool. FFC_ADMIN_LOGIN=required brings
# the login back. Never active together with FYREFLY_CLOUD_ADMIN_ANYWHERE (that would open it to the internet).
LAN_ADMIN_NO_LOGIN = (RELAY_ONLY and os.environ.get("FFC_ADMIN_LOGIN", "").strip().lower() != "required"
                      and os.environ.get("FYREFLY_CLOUD_ADMIN_ANYWHERE") != "1")


def lan_admin_open() -> bool:
    """True when this request may use the operator console without a login (relay, LAN, IP-literal Host)."""
    if not LAN_ADMIN_NO_LOGIN or not lan_request():
        return False
    # Behind a trusted proxy, X-Forwarded-Host/-For rewrite request.host and remote_addr: never open then. Same
    # Config object the per-request ProxyFix switch in app.py reads (Server Settings toggle).
    from production.config import Config as _Cfg

    if getattr(_Cfg, "TRUST_PROXY", False):
        return False
    host = (request.host or "").strip().lower()
    host = host[1:host.index("]")] if host.startswith("[") and "]" in host else host.rsplit(":", 1)[0]
    if host == "localhost":
        return True
    try:  # an IP literal only: a DNS name could be rebound to this address by a foreign page
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def _admin(fn):
    """Admin login + LAN check for the console API (CSRF is added per write route). On the relay a LAN request
    needs no login (see LAN_ADMIN_NO_LOGIN)."""
    from functools import wraps

    @wraps(fn)
    def inner(*a, **kw):
        g = _lan_guard()
        return g if g else fn(*a, **kw)

    with_login = admin_required(inner)

    @wraps(fn)
    def outer(*a, **kw):
        if lan_admin_open():
            return fn(*a, **kw)
        return with_login(*a, **kw)
    return outer


def _json() -> dict:
    return request.get_json(silent=True) or {}


@app.route("/fyrefly-cloud/console", methods=["GET"])
@_admin
def fyrefly_cloud_console():
    from ..helpers.security import generate_csrf_token
    from ..version import APP_VERSION

    return render_template("fyrefly_cloud_console.html", csrf_token=generate_csrf_token(), version=APP_VERSION,
                           relay_only=RELAY_ONLY)


@app.route(ADMIN, methods=["GET"])
@_admin
def api_admin_fyrefly_cloud():
    db = get_db()
    data = cp.status(db)
    data["keys"] = [fk.public(k, db) for k in fk.all_keys(db)]
    data["accounts"] = _accounts_out(db)
    data["alerts"] = led.alerts(db)
    data["eligible_models"] = cp.eligible_models(db)
    data["month_cost_usd"] = led.month_cost(db)
    data["queue"] = queue_status()
    data["warm_now"] = cp.warm_now(data["settings"], time.time())
    from ..helpers import remote_links

    data["allow_internet"] = remote_links.allow_internet(db)
    return _no_store(jsonify({"status": "success", **data}))


@app.route(f"{ADMIN}/pool", methods=["PUT"])
@_admin
@csrf_protect
def api_admin_fyrefly_cloud_pool():
    patch = _json()
    db = get_db()
    try:
        if patch.get("enabled") is True:
            from ..helpers import nebius_cloud as nc, remote_links

            if nc.config_problem():
                return _err(nc.config_problem())
            if not remote_links.allow_internet(db):
                return _err("Turn on \"Allow remote workers over the internet\" first: pool GPUs are reached over SSH.")
        st = cp.save_settings(db, patch)
    except ValueError as exc:
        return _err(str(exc))
    _audit("pool_settings", "pool", by=_actor(), **{k: patch[k] for k in patch if k in cp.DEFAULTS})
    return jsonify({"status": "success", "settings": st})


@app.route(f"{ADMIN}/verified", methods=["GET"])
@_admin
def api_admin_fyrefly_cloud_verified():
    from ..helpers import ffc_verified

    return _no_store(jsonify({"status": "success", "models": ffc_verified.listing(get_db()),
                              "required": ffc_verified.required(get_db()), "trial_minutes": ffc_verified.TRIAL_MINUTES}))


@app.route(f"{ADMIN}/verified/<mid>", methods=["PUT"])
@_admin
@csrf_protect
def api_admin_fyrefly_cloud_verify(mid: str):
    """``{"action": "trial" | "verify" | "unverify", "note": "...", "gpu": "...", "minutes": 120}``.

    ``trial`` opens a window in which keys may run the model so the check can happen; ``verify`` records a passed
    check for the model's current recipe (what ``deploy/models/smoke_test.py`` proved); ``unverify`` withdraws it."""
    from ..helpers import ffc_verified

    data = _json()
    action = str(data.get("action") or "").strip().lower()
    db = get_db()
    if not cp.eligible(db, mid)["ok"]:
        return _err(cp.eligible(db, mid)["reason"] or "Unknown model.", 404, "unknown_model")
    try:
        if action == "trial":
            until = ffc_verified.begin_trial(db, mid, data.get("minutes") or ffc_verified.TRIAL_MINUTES)
            out = {"trial_until": until}
        elif action == "verify":
            out = ffc_verified.mark(db, mid, by=_actor(), basis="smoke", gpu=data.get("gpu") or "", note=data.get("note") or "")
        elif action == "unverify":
            ffc_verified.unmark(db, mid)
            out = {}
        else:
            return _err("action must be trial, verify or unverify.")
    except ValueError as exc:
        return _err(str(exc))
    _audit("model_verification", mid, action=action, by=_actor(), note=str(data.get("note") or "")[:200])
    return jsonify({"status": "success", "model": mid, "state": ffc_verified.status(db, mid), **out})


@app.route(f"{ADMIN}/pool/stop-all", methods=["POST"])
@_admin
@csrf_protect
def api_admin_fyrefly_cloud_stop_all():
    cp.stop_all(get_db())
    _audit("stop_all", "pool", by=_actor())
    return jsonify({"status": "success"})


# ---------------------------------------------------------------- costs
RECONCILE_KEY = "fyrefly_cloud_reconcile"


def _month_arg() -> str:
    return led.valid_month(request.args.get("month") or led.month_of(time.time()))


@app.route(f"{ADMIN}/costs", methods=["GET"])
@_admin
def api_admin_fyrefly_cloud_costs():
    db = get_db()
    try:
        month = _month_arg()
    except ValueError as exc:
        return _err(str(exc))
    rec = cp._get(db, RECONCILE_KEY, {}).get(month)  # noqa: SLF001
    st = cp.settings(db)
    live = [v for v in cp.status(db)["vms"]]
    rep = led.cost_report(db, month, monthly_cap=float(st.get("monthly_cap_usd") or 0), reconcile=rec, live_vms=live)
    rep["caps"] = {"daily_cap_usd": st["daily_cap_usd"], "spend_today_usd": cp.spend_today(db),
                   "monthly_cap_usd": st.get("monthly_cap_usd"), "problem": cp.cap_problem(db, st)}
    return _no_store(jsonify({"status": "success", **rep}))


@app.route(f"{ADMIN}/costs.csv", methods=["GET"])
@_admin
def api_admin_fyrefly_cloud_costs_csv():
    try:
        month = _month_arg()
    except ValueError as exc:
        return _err(str(exc))
    data = led.usage_csv(get_db(), month)
    _audit("costs_export", month, by=_actor())
    return _no_store(Response(data, mimetype="text/csv", headers={
        "Content-Disposition": f'attachment; filename="fyrefly-cloud-usage-{month}.csv"'}))


@app.route(f"{ADMIN}/reconcile", methods=["PUT"])
@_admin
@csrf_protect
def api_admin_fyrefly_cloud_reconcile():
    data = _json()
    db = get_db()
    try:
        month = led.valid_month(data.get("month"))
        billed = data.get("nebius_billed_usd")
        billed = None if billed in (None, "") else round(float(billed), 2)
        if billed is not None and not 0 <= billed <= 1_000_000:
            raise ValueError("The billed amount must be between 0 and 1000000 USD.")
    except (TypeError, ValueError) as exc:
        return _err(str(exc) if "Month" in str(exc) or "billed" in str(exc) else "The billed amount must be a number.")
    allrec = cp._get(db, RECONCILE_KEY, {})  # noqa: SLF001
    if billed is None:
        allrec.pop(month, None)
    else:
        allrec[month] = {"nebius_billed_usd": billed, "note": str(data.get("note") or "")[:300], "at": time.time(),
                         "by": _actor()}
    cp._set(db, RECONCILE_KEY, allrec)  # noqa: SLF001
    _audit("reconcile", month, nebius_billed_usd=billed, by=_actor())
    return jsonify({"status": "success", "reconcile": allrec.get(month)})


# ---------------------------------------------------------------- market, machines, cold starts
_MACHINES: dict = {"at": 0.0, "data": None}


@app.route(f"{ADMIN}/market", methods=["GET"])
@_admin
def api_admin_fyrefly_cloud_market():
    from ..helpers import nebius_cloud as nc

    db = get_db()
    st = cp.settings(db)
    m = nc.market(max_price=float(st["max_price_per_hour"]), excluded_prefixes=list(st["excluded_region_prefixes"]),
                  min_cc=float(st.get("min_compute_capability") or 0), platforms=list(st.get("allowed_platforms") or []) or None,
                  allowed_regions=list(st.get("allowed_regions") or []) or None,
                  price_caps=dict(st.get("max_price_by_platform") or {}))
    from ..helpers.model_catalog import CATALOG_BY_ID

    best = []
    for mid in cp.eligible_models(db):
        try:
            offers = cp.offers_preview(db, mid)
        except Exception:  # noqa: BLE001
            offers = []
        o = offers[0] if offers else None
        best.append({"model": mid, "name": (CATALOG_BY_ID.get(mid) or {}).get("name") or mid,
                     "vram_gb": cp.vram_need(CATALOG_BY_ID.get(mid) or {}),
                     "vram_listed": float((CATALOG_BY_ID.get(mid) or {}).get("min_vram_gb") or 0),
                     "gpu_use": (CATALOG_BY_ID.get(mid) or {}).get("gpu") or "optional",
                     "disk_gb": (CATALOG_BY_ID.get(mid) or {}).get("disk_gb"),
                     "blackwell_ready": cp.blackwell_ready(mid),
                     "gpu": (o or {}).get("gpu"), "region": (o or {}).get("region"),
                     "price_per_hour": (o or {}).get("price_per_hour"), "offers": len(offers)})
    m["models"] = best
    m["settings"] = {k: st.get(k) for k in ("max_price_per_hour", "min_compute_capability", "allowed_platforms",
                                            "allowed_regions", "excluded_region_prefixes", "max_price_by_platform")}
    m["nebius_problem"] = nc.config_problem()
    return _no_store(jsonify({"status": "success", **m}))


@app.route(f"{ADMIN}/machines", methods=["GET"])
@_admin
def api_admin_fyrefly_cloud_machines():
    """Pool records plus what Nebius itself lists (cached 30 s): shows hand-made VMs and orphans too."""
    from ..helpers import nebius_cloud as nc

    db = get_db()
    pool = cp.status(db)["vms"]
    known = {v.get("id") for v in pool}
    nebius, problem = [], ""
    drv = cp.driver()
    if not hasattr(drv, "describe_vms"):
        problem = "This driver cannot list machines."
    elif getattr(drv, "name", "") == "nebius" and nc.config_problem():
        problem = nc.config_problem()
    else:
        # fresh=1 asks Nebius now, but at most every 10 s (a foreign page could fire it from a LAN browser)
        fresh = request.args.get("fresh") == "1" and time.time() - _MACHINES["at"] > 10
        if fresh or time.time() - _MACHINES["at"] > 30 or _MACHINES["data"] is None:
            try:
                _MACHINES.update(at=time.time(), data=drv.describe_vms())
            except Exception as exc:  # noqa: BLE001
                problem = f"Nebius did not answer: {exc}"[:300]
        nebius = [dict(v) for v in (_MACHINES["data"] or [])]
        for v in nebius:
            v["tracked"] = v.get("id") in known
            v["orphan"] = bool(v.get("pool") and v.get("mine") and not v["tracked"])
    return _no_store(jsonify({"status": "success", "pool": pool, "nebius": nebius, "problem": problem,
                              "listed_at": _MACHINES["at"] or None}))


@app.route(f"{ADMIN}/machines/<vm_id>", methods=["DELETE"])
@_admin
@csrf_protect
def api_admin_fyrefly_cloud_machine_delete(vm_id: str):
    """Delete one machine: a pool VM goes through the pool (worker record, deployments, ledger); an untracked VM
    only if it carries this pool's label (hand-made VMs are deleted in the Nebius console, not here)."""
    db = get_db()
    if not re.match(r"^computeinstance-[a-z0-9]{6,40}$", vm_id):
        return _err("Not a Nebius instance id.", 400)
    with cp._LOCK:  # noqa: SLF001
        data = cp.vms(db)
        if vm_id in data:
            data[vm_id]["error"] = "Deleted by an admin."
            data[vm_id]["state"] = "deleting"
            cp._save_vms(db, data)  # noqa: SLF001 - the next tick deletes it
            tracked_hit = True
        else:
            tracked_hit = False
    if tracked_hit:
        cp.nudge(app)
        _audit("machine_delete", vm_id, tracked=True, by=_actor())
        return jsonify({"status": "success", "queued": True})
    listed = {v.get("id"): v for v in (_MACHINES["data"] or [])}
    v = listed.get(vm_id)
    if not v or not (v.get("pool") and v.get("mine")):
        return _err("Only this pool's own VMs can be deleted here; delete other VMs in the Nebius console.", 403)
    try:
        cp.driver().delete(vm_id)
    except Exception as exc:  # noqa: BLE001
        return _err(f"Nebius refused: {exc}"[:300], 502)
    _MACHINES["at"] = 0.0
    _audit("machine_delete", vm_id, tracked=False, by=_actor())
    return jsonify({"status": "success", "queued": False})


@app.route(f"{ADMIN}/machines/<vm_id>/stop", methods=["POST"])
@_admin
@csrf_protect
def api_admin_fyrefly_cloud_machine_stop(vm_id: str):
    """Hibernate (Nebius API stop) a ready pool VM to $0/hr GPU while keeping its disk warm for fast wake."""
    if not re.match(r"^computeinstance-[a-z0-9]{6,40}$", vm_id):
        return _err("Not a Nebius instance id.", 400)
    if not cp.hibernate_vm(get_db(), vm_id):
        return _err("Only a ready pool VM on a hibernation-capable driver can be hibernated.", 409)
    _MACHINES["at"] = 0.0
    _audit("machine_stop", vm_id, by=_actor())
    return jsonify({"status": "success", "queued": True})


@app.route(f"{ADMIN}/machines/<vm_id>/wake", methods=["POST"])
@_admin
@csrf_protect
def api_admin_fyrefly_cloud_machine_wake(vm_id: str):
    """Wake a hibernated (stopped) pool VM on its cached model."""
    if not re.match(r"^computeinstance-[a-z0-9]{6,40}$", vm_id):
        return _err("Not a Nebius instance id.", 400)
    if not cp.wake_vm(get_db(), vm_id):
        return _err("Only a stopped pool VM with cached models can be woken.", 409)
    _MACHINES["at"] = 0.0
    _audit("machine_wake", vm_id, by=_actor())
    return jsonify({"status": "success", "queued": True})


@app.route(f"{ADMIN}/ttfr", methods=["GET"])
@_admin
def api_admin_fyrefly_cloud_ttfr():
    try:
        days = max(1, min(365, int(request.args.get("days") or 30)))
    except ValueError:
        return _err("days must be a number.")
    return _no_store(jsonify({"status": "success", **led.ttfr_stats(get_db(), days)}))


# ---------------------------------------------------------------- accounts
def _accounts_out(db):
    out = []
    keys = fk.all_keys(db)
    for a in led.accounts(db):
        a = dict(a)
        a["month_spent_usd"] = led.account_month_spend(db, a["id"])
        a["keys"] = sum(1 for k in keys if k.get("account_id") == a["id"] and not k.get("revoked"))
        out.append(a)
    return out


@app.route(f"{ADMIN}/accounts", methods=["GET"])
@_admin
def api_admin_fyrefly_cloud_accounts():
    return _no_store(jsonify({"status": "success", "accounts": _accounts_out(get_db())}))


@app.route(f"{ADMIN}/accounts", methods=["POST"])
@_admin
@csrf_protect
def api_admin_fyrefly_cloud_account_create():
    try:
        acc = led.create_account(get_db(), _json())
    except ValueError as exc:
        return _err(str(exc))
    _audit("account_create", acc["id"], name=acc["name"], markup_pct=acc.get("markup_pct"), by=_actor())
    return jsonify({"status": "success", "account": acc})


@app.route(f"{ADMIN}/accounts/<aid>", methods=["PATCH"])
@_admin
@csrf_protect
def api_admin_fyrefly_cloud_account_update(aid: str):
    data = _json()
    try:
        acc = led.update_account(get_db(), aid, data)
    except ValueError as exc:
        return _err(str(exc), 404 if "Unknown" in str(exc) else 400)
    _audit("account_update", aid, by=_actor(), **{k: data[k] for k in data if k in
                                                  ("name", "markup_pct", "monthly_budget_usd", "archived")})
    return jsonify({"status": "success", "account": acc})


# ---------------------------------------------------------------- keys
_KEY_FIELDS = ("account_id", "monthly_budget_usd", "warn_pct", "rate_per_min", "scopes", "allowed_cidrs", "notes",
               "max_request_minutes")


@app.route(f"{ADMIN}/keys", methods=["POST"])
@_admin
@csrf_protect
def api_admin_fyrefly_cloud_key_create():
    data = _json()
    db = get_db()
    try:
        token, rec = fk.create_key(db, data.get("name"), data.get("budget_usd") or 0,
                                   max_concurrent=data.get("max_concurrent", 2),
                                   allowed_models=data.get("allowed_models"), days_valid=data.get("days_valid", 0),
                                   **{k: data[k] for k in _KEY_FIELDS if k in data})
    except ValueError as exc:
        return _err(str(exc))
    _audit("key_create", rec["id"], name=rec["name"], account=rec["account_id"], budget_usd=rec["budget_usd"],
           monthly_budget_usd=rec["monthly_budget_usd"], by=_actor())
    return _no_store(jsonify({"status": "success", "key": token, "record": fk.public(rec, db)}))


@app.route(f"{ADMIN}/keys/<kid>", methods=["PATCH"])
@_admin
@csrf_protect
def api_admin_fyrefly_cloud_key_update(kid: str):
    data = _json()
    db = get_db()
    try:
        rec = fk.update_key(db, kid, data)
    except ValueError as exc:
        return _err(str(exc), 404 if "Unknown" in str(exc) else 400)
    _audit("key_update", kid, by=_actor(), fields=sorted(data))
    return jsonify({"status": "success", "record": fk.public(rec, db)})


@app.route(f"{ADMIN}/keys/<kid>/rotate", methods=["POST"])
@_admin
@csrf_protect
def api_admin_fyrefly_cloud_key_rotate(kid: str):
    db = get_db()
    try:
        token, rec = fk.rotate_key(db, kid, _json().get("grace_hours", 24))
    except ValueError as exc:
        return _err(str(exc), 404 if "Unknown" in str(exc) else 400)
    _audit("key_rotate", kid, new_key=rec["id"], by=_actor())
    return _no_store(jsonify({"status": "success", "key": token, "record": fk.public(rec, db)}))


@app.route(f"{ADMIN}/keys/<kid>/usage", methods=["GET"])
@_admin
def api_admin_fyrefly_cloud_key_usage(kid: str):
    db = get_db()
    if not fk.get_key(db, kid):
        return _err("Unknown key.", 404)
    try:
        month = _month_arg()
    except ValueError as exc:
        return _err(str(exc))
    first, last, _ = led._month_bounds(month)  # noqa: SLF001
    out = {g: led.usage_summary(db, key_id=kid, first=first, last=last, group_by=g) for g in ("day", "model", "tag", "kind")}
    out["requests"] = led.usage_rows(db, key_id=kid, first=first, last=last, limit=100)
    return _no_store(jsonify({"status": "success", "month": month, **out}))


@app.route(f"{ADMIN}/keys/<kid>", methods=["DELETE"])
@_admin
@csrf_protect
def api_admin_fyrefly_cloud_key_revoke(kid: str):
    db = get_db()
    try:
        rec = fk.revoke_key(db, kid)
    except ValueError as exc:
        return _err(str(exc), 404)
    _audit("key_revoke", kid, name=rec.get("name"), by=_actor())
    return jsonify({"status": "success", "record": fk.public(rec, db)})


# ---------------------------------------------------------------- alerts
@app.route(f"{ADMIN}/alerts", methods=["GET"])
@_admin
def api_admin_fyrefly_cloud_alerts():
    return _no_store(jsonify({"status": "success",
                              "alerts": led.alerts(get_db(), include_acked=request.args.get("all") == "1")}))


@app.route(f"{ADMIN}/alerts/<path:aid>/ack", methods=["POST"])
@_admin
@csrf_protect
def api_admin_fyrefly_cloud_alert_ack(aid: str):
    led.ack_alert(get_db(), aid)
    return jsonify({"status": "success"})


# =========================================================================== client: this Phonos uses FyreFly Cloud
@app.route("/api/fyrefly-cloud/my-usage", methods=["GET"])
@login_required
def api_fyrefly_cloud_my_usage():
    """The signed-in user's GPU use this month and their contingents (shown next to cloud jobs)."""
    from ..helpers import fyrefly_cloud_client as fcc

    db = get_db()
    if not fcc.connected(db):
        return jsonify({"status": "success", "connected": False})
    return _no_store(jsonify({"status": "success", "connected": True, **fcc.user_contingent(db, session.get("user_id"))}))


@app.route("/api/fyrefly-cloud/prewarm/<mid>", methods=["POST"])
@login_required
@csrf_protect
def api_fyrefly_cloud_prewarm(mid: str):
    """Any signed-in user: "I am about to run this model" (job form opened). Starts the cloud GPU early."""
    from ..helpers import fyrefly_cloud_client as fcc

    if not re.match(r"^[a-z0-9][a-z0-9._-]{0,63}$", mid):
        return _err("Bad model id.", 400)
    db = get_db()
    if not fcc.may_autostart(db, session.get("user_id"), mid):
        return jsonify({"status": "success", "sent": False, "reason": "not allowed to start a cloud GPU"})
    return jsonify({"status": "success", "sent": fcc.prewarm(db, mid)})


@app.route(f"{ADMIN}/connection/backends", methods=["GET"])
@admin_required
def api_admin_model_backends():
    """Per model: available backends (local, FyreFly GPU, NVIDIA), the one in use, the admin's pin, FyreFly mode."""
    from ..helpers import backend_router as br

    return _no_store(jsonify({"status": "success", **br.overview(get_db())}))


@app.route(f"{ADMIN}/connection/backends", methods=["PUT"])
@admin_required
@csrf_protect
def api_admin_model_backends_save():
    from ..helpers import backend_router as br

    from ..helpers import fyrefly_cloud_client as fcc

    db = get_db()
    data = _json()
    before = br.settings(db)["fyrefly"]
    try:
        st = br.save_settings(db, data)
        br.apply(db)
    except ValueError as exc:
        return _err(str(exc))
    for mid, v in st["fyrefly"].items():  # switched to "deployed": boot now with the keep time (dynamic boots on a job)
        old = before.get(mid) or {}
        if v["mode"] == "deployed" and (old.get("mode") != "deployed" or old.get("keep_minutes") != v["keep_minutes"]):
            try:
                fcc.relay_json(db, f"/api/cloud/v1/models/{mid}/warm", "POST", {"keep_minutes": br.keep_minutes(db, mid)})
            except RuntimeError as exc:
                logger.warning("FyreFly Cloud: starting %s failed: %s", mid, exc)
        if old.get("mode") == "deployed" and v["mode"] != "deployed":
            try:
                fcc.relay_json(db, f"/api/cloud/v1/models/{mid}/hold", "DELETE")
            except RuntimeError:
                pass
    for mid, old in before.items():
        if mid not in st["fyrefly"] and old.get("mode") == "deployed":
            try:
                fcc.relay_json(db, f"/api/cloud/v1/models/{mid}/hold", "DELETE")
            except RuntimeError:
                pass
    _audit("model_backends", "client", by=_actor(), models=sorted(set(data.get("fyrefly") or {}) | set(data.get("choice") or {})))
    return jsonify({"status": "success", **br.overview(db)})


@app.route(f"{ADMIN}/connection/autostart", methods=["GET"])
@admin_required
def api_admin_fyrefly_cloud_autostart():
    from ..helpers import fyrefly_cloud_client as fcc

    db = get_db()
    users = []
    try:
        users = [dict(r) if not isinstance(r, dict) else r for r in
                 db.execute("SELECT id, username FROM users ORDER BY username").fetchall() or []][:500]
    except Exception:  # noqa: BLE001
        pass
    models = fcc.cloud_models(db) if fcc.connected(db) else []
    status = {}
    if models:
        try:
            listing = fcc._call(fcc.settings(db)["url"], fcc._key(db), "/api/cloud/v1/models", timeout=8)  # noqa: SLF001
            status = {m["id"]: m.get("state") for m in listing.get("models") or []}
        except RuntimeError:
            pass
    return jsonify({"status": "success", "rules": fcc.autostart_rules(db), "models": models, "model_state": status,
                    "users": [{"id": u["id"], "name": u.get("username")} for u in users]})


@app.route(f"{ADMIN}/connection/autostart", methods=["PUT"])
@admin_required
@csrf_protect
def api_admin_fyrefly_cloud_autostart_save():
    from ..helpers import fyrefly_cloud_client as fcc

    try:
        rules = fcc.save_autostart(get_db(), _json())
    except ValueError as exc:
        return _err(str(exc))
    _audit("client_autostart", "client", by=_actor())
    return jsonify({"status": "success", "rules": rules})


@app.route(f"{ADMIN}/connection/start/<mid>", methods=["POST"])
@admin_required
@csrf_protect
def api_admin_fyrefly_cloud_start_now(mid: str):
    """Admin: start the GPU for a cloud model now (for users who may not start one themselves)."""
    from ..helpers import fyrefly_cloud_client as fcc

    db = get_db()
    if mid not in fcc.cloud_models(db):
        return _err("That model is not deployed to FyreFly Cloud.", 404)
    try:
        r = fcc._call(fcc.settings(db)["url"], fcc._key(db), f"/api/cloud/v1/models/{mid}/warm", method="POST")  # noqa: SLF001
    except RuntimeError as exc:
        return _err(str(exc), 502)
    _audit("client_start_now", mid, by=_actor())
    return jsonify({"status": "success", "state": r.get("state"), "stage": r.get("stage")})


@app.route(f"{ADMIN}/connection/health", methods=["GET"])
@admin_required
def api_admin_fyrefly_cloud_health():
    """Is the stored key valid right now? (disconnected / valid / invalid / unreachable, with the relay's account.)"""
    from ..helpers import fyrefly_cloud_client as fcc

    return _no_store(jsonify({"status": "success", **fcc.health(get_db(), timeout=4.0 if request.args.get("quick") else 8.0)}))


@app.route(f"{ADMIN}/connection/console", methods=["GET"])
@admin_required
def api_admin_fyrefly_cloud_console_data():
    """The FyreFly Cloud console of a connected Phonos: health, models + GPU state, usage, latest requests."""
    from ..helpers import fyrefly_cloud_client as fcc

    try:
        month = _month_arg()
    except ValueError as exc:
        return _err(str(exc))
    return _no_store(jsonify({"status": "success", **fcc.console_data(get_db(), month)}))


@app.route(f"{ADMIN}/connection/price/<mid>", methods=["GET"])
@admin_required
def api_admin_fyrefly_cloud_price(mid: str):
    from ..helpers import fyrefly_cloud_client as fcc

    try:
        return _no_store(jsonify(fcc.model_price(get_db(), mid)))
    except (ValueError, RuntimeError) as exc:
        return _err(str(exc), 502 if isinstance(exc, RuntimeError) else 400)


@app.route(f"{ADMIN}/connection", methods=["GET"])
@admin_required
def api_admin_fyrefly_cloud_connection():
    from ..helpers import fyrefly_cloud_client as fcc

    return jsonify({"status": "success", **fcc.public_status(get_db())})


@app.route(f"{ADMIN}/connection", methods=["PUT"])
@admin_required
@csrf_protect
def api_admin_fyrefly_cloud_connect():
    from ..helpers import fyrefly_cloud_client as fcc

    data = _json()
    try:
        st = fcc.connect(get_db(), data.get("url"), data.get("key"))
    except (ValueError, RuntimeError) as exc:
        return _err(str(exc))
    _audit("connect", "client", url=st["url"], by=_actor())
    return jsonify({"status": "success", **st})


@app.route(f"{ADMIN}/connection", methods=["DELETE"])
@admin_required
@csrf_protect
def api_admin_fyrefly_cloud_disconnect():
    from ..helpers import fyrefly_cloud_client as fcc

    fcc.disconnect(get_db())
    _audit("disconnect", "client", by=_actor())
    return jsonify({"status": "success"})


@app.route(f"{ADMIN}/connection/usage", methods=["GET"])
@admin_required
def api_admin_fyrefly_cloud_client_usage():
    from ..helpers import fyrefly_cloud_client as fcc

    try:
        month = _month_arg()
    except ValueError as exc:
        return _err(str(exc))
    return _no_store(jsonify({"status": "success", **fcc.usage_report(get_db(), month)}))


@app.route(f"{ADMIN}/connection/limits", methods=["PUT"])
@admin_required
@csrf_protect
def api_admin_fyrefly_cloud_client_limits():
    from ..helpers import fyrefly_cloud_client as fcc

    try:
        lim = fcc.save_limits(get_db(), _json())
    except ValueError as exc:
        return _err(str(exc))
    _audit("client_limits", "client", by=_actor())
    return jsonify({"status": "success", "limits": lim})
