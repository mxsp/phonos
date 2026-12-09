"""FyreFly Cloud GPU: the relay's public gateway (API keys) and its LAN-only admin (roadmap task 56).

Public, through cloud.fyreflysystems.de (``Authorization: Bearer ffc_…``):
  GET  /api/cloud/v1/hello                         service check, no key
  GET  /api/cloud/v1/account                       the key's budget, spend, limits
  GET  /api/cloud/v1/models                        models the key may run, with their state
  GET  /api/cloud/v1/models/<id>                   state of one model (ready / starting / error); keeps it wanted
  POST /api/cloud/v1/models/<id>/warm              ask for it now (rents and prepares a GPU if needed)
  ANY  /api/cloud/v1/run/<id>/<path>               forwarded to the model container when ready; 503 + Retry-After
                                                   while the GPU is starting; 202 + request id when it takes long
  GET  /api/cloud/v1/result/<request id>           the result of a long call (202 again while still running)

Admin (Phonos admin login AND a request from the local network; never through the tunnel):
  GET    /api/admin/fyrefly-cloud                  pool status + settings, keys, eligible models
  PUT    /api/admin/fyrefly-cloud/pool             change pool settings
  POST   /api/admin/fyrefly-cloud/pool/stop-all    off switch: no new GPUs, delete every pool VM
  POST   /api/admin/fyrefly-cloud/keys             create a key (shown once)
  PATCH  /api/admin/fyrefly-cloud/keys/<id>        change its budget
  DELETE /api/admin/fyrefly-cloud/keys/<id>        revoke it
"""
from __future__ import annotations

import ipaddress
import logging
import os
import re
import time
import urllib.error
import urllib.request

from flask import Response, jsonify, request, session

from ..app import app
from ..helpers import admin_required, get_db
from ..helpers import cloud_pool as cp
from ..helpers import fyrefly_keys as fk
from ..helpers.security import csrf_protect

logger = logging.getLogger(__name__)
PUBLIC = "/api/cloud/v1"
ADMIN = "/api/admin/fyrefly-cloud"
MAX_BODY = 64 * 1024 * 1024
RUN_TIMEOUT = 3600
_SUBPATH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9/_.-]{0,300}$")
_HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers",
        "transfer-encoding", "upgrade", "host", "content-length", "authorization", "cookie"}


def _err(msg: str, code: int = 400, **extra):
    return jsonify({"status": "error", "message": msg, **extra}), code


def _audit(action: str, ref: str, **details) -> None:
    try:
        from ..helpers.audit_log import log_audit_event

        log_audit_event("admin.fyrefly_cloud", action, result="success", resource_type="fyrefly_cloud",
                        resource_id=ref, details=details or None)
    except Exception as exc:  # noqa: BLE001
        logger.warning("FyreFly Cloud audit log failed (%s %s): %s", action, ref, exc)


# =========================================================================== public gateway
def _relay_on(db) -> bool:
    return bool(cp.settings(db)["enabled"])


def _key(db):
    rec = fk.verify(db, request.headers.get("Authorization"))
    return rec


@app.route(f"{PUBLIC}/hello", methods=["GET"])
def api_cloud_hello():
    db = get_db()
    from ..version import APP_VERSION

    return jsonify({"service": "fyrefly-cloud", "api": 1, "version": APP_VERSION, "pool": _relay_on(db)})


@app.route(f"{PUBLIC}/account", methods=["GET"])
def api_cloud_account():
    db = get_db()
    try:
        rec = _key(db)
    except fk.KeyError_ as exc:
        return _err(str(exc), 401)
    st = cp.settings(db)
    return jsonify({"status": "success", "key": fk.public(rec), "pool": st["enabled"],
                    "max_price_per_hour": st["max_price_per_hour"], "idle_minutes": st["idle_minutes"]})


@app.route(f"{PUBLIC}/models", methods=["GET"])
def api_cloud_models():
    db = get_db()
    try:
        rec = _key(db)
    except fk.KeyError_ as exc:
        return _err(str(exc), 401)
    from ..helpers.model_catalog import CATALOG_BY_ID

    allowed = rec.get("allowed_models") or []
    out = []
    for mid in cp.eligible_models(db):
        if allowed and mid not in allowed:
            continue
        m = CATALOG_BY_ID.get(mid) or {}
        out.append({"id": mid, "name": m.get("name"), "api_path": m.get("api_path"), "min_vram_gb": m.get("min_vram_gb"),
                    "state": _model_state(db, mid)})
    return jsonify({"status": "success", "models": out, "pool": _relay_on(db)})


def _model_state(db, mid: str) -> str:
    for vm in cp.vms(db).values():
        if mid in (vm.get("models") or []):
            d = cp._deployment(db, mid) or {}  # noqa: SLF001
            return "ready" if vm.get("state") == "ready" and d.get("status") == "running" else "starting"
    return "cold"


def _request(db, mid: str):
    try:
        rec = _key(db)
        fk.check_model(rec, mid)
        fk.check_budget(rec)
    except fk.KeyError_ as exc:
        return None, _err(str(exc), 401 if "key" in str(exc).lower() and "may not" not in str(exc) else 403)
    if not _relay_on(db):
        return None, _err("The FyreFly Cloud GPU pool is switched off right now.", 503)
    return rec, None


@app.route(f"{PUBLIC}/models/<mid>", methods=["GET"])
@app.route(f"{PUBLIC}/models/<mid>/warm", methods=["POST"])
def api_cloud_model_state(mid: str):
    db = get_db()
    rec, err = _request(db, mid)
    if err:
        return err
    r = cp.request_model(db, mid)
    code = 200 if r["state"] in ("ready", "starting") else 409
    r.pop("url", None)  # the container address is the relay's business
    return jsonify({"status": "success" if code == 200 else "error", **r}), code


# Long model calls: Cloudflare ends a proxied response after ~100 s, so a call that is not done within WAIT_S
# answers 202 + a request id, and the caller fetches the result from /result/<id> (long-polling, WAIT_S each).
WAIT_S = 50
RESULT_TTL = 3600
MAX_RESULT_BYTES = 256 * 1024 * 1024
_RESULTS: dict = {}
_RESULTS_LOCK = __import__("threading").Lock()


def _gc_results() -> None:
    now = time.time()
    with _RESULTS_LOCK:
        for rid in [r for r, v in _RESULTS.items() if now - v["created"] > RESULT_TTL]:
            _RESULTS.pop(rid, None)


def _upstream_call(rid: str, kid: str, mid: str, target: str, method: str, headers: dict, body, price: float) -> None:
    import threading as _t  # noqa: F401 - runs in its own thread

    entry = _RESULTS[rid]
    started = time.time()
    try:
        try:
            resp = urllib.request.urlopen(urllib.request.Request(target, data=body, method=method, headers=headers),
                                          timeout=RUN_TIMEOUT)
            status = resp.status
        except urllib.error.HTTPError as exc:
            resp, status = exc, exc.code
        data = resp.read(MAX_RESULT_BYTES)
        out_headers = {k: v for k, v in resp.headers.items() if k.lower() not in _HOP}
        resp.close()
        entry.update(status=status, headers=out_headers, body=data, done=True)
    except Exception as exc:  # noqa: BLE001
        msg = ('{"status": "error", "message": "The model did not answer: %s"}' % str(exc).replace('"', "'")).encode()
        entry.update(status=502, headers={"Content-Type": "application/json"}, body=msg, done=True)
    finally:
        entry["event"].set()
        with app.app_context():
            d2 = get_db()
            cp.job_finished(d2, mid)
            fk.charge(d2, kid, price * (time.time() - started) / 3600)
        fk.release(entry["rec"])


def _answer(rid: str):
    """The stored response once done (and forget it), else 202 with the id to poll."""
    entry = _RESULTS.get(rid)
    if entry is None:
        return _err("Unknown or expired request id.", 404)
    entry["event"].wait(WAIT_S)
    if not entry.get("done"):
        resp = jsonify({"status": "running", "request_id": rid, "retry_after": 2})
        resp.status_code = 202
        resp.headers["X-FFC-Request-Id"] = rid
        return resp
    with _RESULTS_LOCK:
        _RESULTS.pop(rid, None)
    return Response(entry["body"], status=entry["status"], headers=entry["headers"])


@app.route(f"{PUBLIC}/run/<mid>/<path:sub>", methods=["GET", "POST", "PUT"])
def api_cloud_run(mid: str, sub: str):
    import secrets as _secrets
    import threading as _threading

    db = get_db()
    rec, err = _request(db, mid)
    if err:
        return err
    if not _SUBPATH_RE.match(sub) or ".." in sub:
        return _err("Bad model path.", 400)
    if (request.content_length or 0) > MAX_BODY:
        return _err("Request body too large.", 413)
    if request.method == "GET" and (sub.startswith("v1/health") or sub in ("v1/info", "info")):
        return _status_probe(db, mid, sub)
    r = cp.request_model(db, mid)
    if r["state"] == "starting":
        resp = jsonify({"status": "starting", "stage": r.get("stage"), "retry_after": 10})
        resp.status_code = 503
        resp.headers["Retry-After"] = "10"
        return resp
    if r["state"] != "ready":
        return _err(r.get("error") or "The model is not available.", 409)
    try:
        fk.acquire(rec)
    except fk.KeyError_ as exc:
        return _err(str(exc), 429)
    _gc_results()
    base = r["url"].split("/", 3)
    target = f"{base[0]}//{base[2]}/{sub}" + (f"?{request.query_string.decode()}" if request.query_string else "")
    headers = {k: v for k, v in request.headers.items() if k.lower() not in _HOP}
    body = request.get_data() if request.method in ("POST", "PUT") else None
    price = float((r.get("vm") or {}).get("price_per_hour") or 0)
    rid = _secrets.token_urlsafe(18)
    with _RESULTS_LOCK:
        _RESULTS[rid] = {"created": time.time(), "kid": rec["id"], "event": _threading.Event(), "done": False, "rec": rec}
    cp.job_started(db, mid)
    _threading.Thread(target=_upstream_call, args=(rid, rec["id"], mid, target, request.method, headers, body, price),
                      daemon=True, name=f"ffc-run-{mid}").start()
    return _answer(rid)


def _status_probe(db, mid: str, sub: str):
    """Health / info checks (status pages poll them): answered from the current state, without recording
    demand or a job, so an open status page never rents a GPU or keeps an idle one alive."""
    d = cp._deployment(db, mid) or {}  # noqa: SLF001
    vm = next((v for v in cp.vms(db).values() if mid in (v.get("models") or [])), None)
    if vm and vm.get("state") == "ready" and d.get("status") == "running" and d.get("url"):
        base = d["url"].split("/", 3)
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
        rec = _key(db)
    except fk.KeyError_ as exc:
        return _err(str(exc), 401)
    entry = _RESULTS.get(rid)
    if entry is None or entry.get("kid") != rec["id"]:
        return _err("Unknown or expired request id.", 404)  # a key only sees its own results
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
        return _err("FyreFly Cloud administration is only available from the local network.", 403)
    return None


def _actor() -> str:
    return str(session.get("username") or session.get("user_id") or "")


@app.route(ADMIN, methods=["GET"])
@admin_required
def api_admin_fyrefly_cloud():
    g = _lan_guard()
    if g:
        return g
    db = get_db()
    data = cp.status(db)
    data["keys"] = [fk.public(k) for k in sorted(fk.keys(db).values(), key=lambda k: k.get("created") or 0, reverse=True)]
    data["eligible_models"] = cp.eligible_models(db)
    from ..helpers import remote_links

    data["allow_internet"] = remote_links.allow_internet(db)
    resp = jsonify({"status": "success", **data})
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route(f"{ADMIN}/pool", methods=["PUT"])
@admin_required
@csrf_protect
def api_admin_fyrefly_cloud_pool():
    g = _lan_guard()
    if g:
        return g
    patch = request.get_json(silent=True) or {}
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


@app.route(f"{ADMIN}/pool/stop-all", methods=["POST"])
@admin_required
@csrf_protect
def api_admin_fyrefly_cloud_stop_all():
    g = _lan_guard()
    if g:
        return g
    cp.stop_all(get_db())
    _audit("stop_all", "pool", by=_actor())
    return jsonify({"status": "success"})


@app.route(f"{ADMIN}/keys", methods=["POST"])
@admin_required
@csrf_protect
def api_admin_fyrefly_cloud_key_create():
    g = _lan_guard()
    if g:
        return g
    data = request.get_json(silent=True) or {}
    db = get_db()
    try:
        token, rec = fk.create_key(db, data.get("name"), data.get("budget_usd"), max_concurrent=data.get("max_concurrent", 2),
                                   allowed_models=data.get("allowed_models"), days_valid=data.get("days_valid", 0))
    except ValueError as exc:
        return _err(str(exc))
    _audit("key_create", rec["id"], name=rec["name"], budget_usd=rec["budget_usd"], by=_actor())
    resp = jsonify({"status": "success", "key": token, "record": fk.public(rec)})
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route(f"{ADMIN}/keys/<kid>", methods=["PATCH"])
@admin_required
@csrf_protect
def api_admin_fyrefly_cloud_key_budget(kid: str):
    g = _lan_guard()
    if g:
        return g
    try:
        rec = fk.update_budget(get_db(), kid, (request.get_json(silent=True) or {}).get("budget_usd"))
    except ValueError as exc:
        return _err(str(exc), 404 if "Unknown" in str(exc) else 400)
    _audit("key_budget", kid, budget_usd=rec["budget_usd"], by=_actor())
    return jsonify({"status": "success", "record": fk.public(rec)})


@app.route(f"{ADMIN}/keys/<kid>", methods=["DELETE"])
@admin_required
@csrf_protect
def api_admin_fyrefly_cloud_key_revoke(kid: str):
    g = _lan_guard()
    if g:
        return g
    try:
        rec = fk.revoke_key(get_db(), kid)
    except ValueError as exc:
        return _err(str(exc), 404)
    _audit("key_revoke", kid, name=rec.get("name"), by=_actor())
    return jsonify({"status": "success", "record": fk.public(rec)})


# =========================================================================== client: this Phonos uses FyreFly Cloud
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

    data = request.get_json(silent=True) or {}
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
