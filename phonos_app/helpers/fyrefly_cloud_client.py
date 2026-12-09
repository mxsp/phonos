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
"""
from __future__ import annotations

import json
import logging
import re
import socket
import threading
import time
import urllib.error
import urllib.request
import uuid
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

SETTINGS_KEY = "fyrefly_cloud_client"
TARGET_ID = "fyrefly-cloud"
DEFAULT_URL = "https://cloud.fyreflysystems.de"
COLD_START_WAIT = 45 * 60   # how long a request may wait for a GPU to start
RUN_TIMEOUT = 3600
_URL_RE = re.compile(r"^https?://[A-Za-z0-9.-]+(:\d{1,5})?$")
_KEY_RE = re.compile(r"^ffc_[0-9a-f]{8}_[A-Za-z0-9_-]{30,60}$")
_FWD: Dict[str, Any] = {}
_LOCK = threading.RLock()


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
            "checked_at": s.get("checked_at")}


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
        raise RuntimeError(msg or f"FyreFly Cloud answered HTTP {exc.code}") from None
    except (urllib.error.URLError, OSError) as exc:
        raise RuntimeError(f"FyreFly Cloud is not reachable: {getattr(exc, 'reason', exc)}") from None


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
def deploy_model(app, db, model: Dict[str, Any], actor_id: Optional[int]) -> str:
    """Point ``model`` at the relay. Returns a finished deploy job id for the usual job watcher."""
    from . import model_deploy as dep

    if not connected(db):
        raise ValueError("Connect FyreFly Cloud first (Model Library → FyreFly Cloud).")
    s = settings(db)
    r = _call(s["url"], _key(db), f"/api/cloud/v1/models/{model['id']}/warm", method="POST")
    port = _start_forwarder(model["id"], s["url"], _key(db))
    url = f"http://127.0.0.1:{port}{model['api_path']}"
    with dep._STORE_LOCK:  # noqa: SLF001
        dep._set_override(db, model, url, actor_id)  # noqa: SLF001
        dep._register_custom_model(db, model, url, actor_id)  # noqa: SLF001
        dep._save_deployment(db, model["id"], {"target": TARGET_ID, "status": "running", "live_state": "running",  # noqa: SLF001
                                               "url": url, "forward_port": port, "cloud": True, "device": "cuda",
                                               "error": ""})
    job_id = uuid.uuid4().hex[:12]
    stage = r.get("stage") or r.get("state")
    with dep._JOBS_LOCK:  # noqa: SLF001
        dep._JOBS[job_id] = {"id": job_id, "model_id": model["id"], "target": TARGET_ID, "port": port, "state": "done",  # noqa: SLF001
                             "step": "Ready", "started_at": dep._now(), "url": url, "log_total": 3,  # noqa: SLF001
                             "log": ["Connected to FyreFly Cloud GPU.",
                                     f"The relay is preparing a GPU ({stage}); the first job waits for it, later "
                                     "jobs run right away while the GPU is warm.",
                                     f"Ready: {url} (forwarded to {s['url']} with your API key)."]}
    return job_id


def remove_model(db, model_id: str) -> None:
    from . import model_deploy as dep

    _stop_forwarder(model_id)
    with dep._STORE_LOCK:  # noqa: SLF001
        dep.stop_using(db, model_id)
        dep._save_deployment(db, model_id, None)  # noqa: SLF001


def ensure_forwarders(db) -> None:
    """After a restart: reopen the forwarders of models deployed to FyreFly Cloud on their recorded ports."""
    from . import model_deploy as dep

    if not connected(db):
        return
    s = settings(db)
    for mid, d in dep.list_deployments(db).items():
        if d.get("target") == TARGET_ID and d.get("forward_port"):
            try:
                _start_forwarder(mid, s["url"], _key(db), int(d["forward_port"]))
            except OSError as exc:
                logger.warning("FyreFly Cloud forwarder for %s: %s", mid, exc)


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
        cur["listener"].close()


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
        length = int(headers.get("content-length") or 0)
        while len(body) < length:
            chunk = conn.recv(min(1 << 20, length - len(body)))
            if not chunk:
                return
            body += chunk
        sub = path.lstrip("/")
        target = f"{cfg['url'].rstrip('/')}/api/cloud/v1/run/{model_id}/{sub}"
        fwd_headers = {k: v for k, v in headers.items()
                       if k in ("content-type", "accept", "nvcf-poll-seconds", "x-request-id")}
        fwd_headers["Authorization"] = f"Bearer {cfg['key']}"
        fwd_headers["User-Agent"] = "phonos-fyrefly-cloud/1.0"
        deadline = time.monotonic() + COLD_START_WAIT
        while True:
            req = urllib.request.Request(target, data=body if method in ("POST", "PUT") else None, method=method,
                                         headers=fwd_headers)
            try:
                resp = urllib.request.urlopen(req, timeout=RUN_TIMEOUT)
                status, rhead, rbody = resp.status, resp.headers, resp
                rid = resp.headers.get("X-FFC-Request-Id") if status == 202 else None
                while rid:  # long call: the relay answers 202 + id within ~50 s; fetch the result until it is done
                    resp.close()
                    resp = urllib.request.urlopen(urllib.request.Request(
                        f"{cfg['url'].rstrip('/')}/api/cloud/v1/result/{rid}",
                        headers={"Authorization": f"Bearer {cfg['key']}", "User-Agent": "phonos-fyrefly-cloud/1.0"}),
                        timeout=120)
                    status, rhead, rbody = resp.status, resp.headers, resp
                    rid = resp.headers.get("X-FFC-Request-Id") if status == 202 else None
            except urllib.error.HTTPError as exc:
                if exc.code == 503 and method in ("POST", "PUT") and time.monotonic() < deadline:
                    try:
                        wait = min(30, max(3, int(exc.headers.get("Retry-After") or 10)))
                    except ValueError:
                        wait = 10
                    exc.close()
                    time.sleep(wait)  # the relay is renting / preparing the GPU
                    continue
                status, rhead, rbody = exc.code, exc.headers, exc
            except (urllib.error.URLError, OSError) as exc:
                msg = json.dumps({"status": "error", "message": f"FyreFly Cloud not reachable: {exc}"}).encode()
                conn.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Type: application/json\r\nConnection: close\r\n"
                             b"Content-Length: " + str(len(msg)).encode() + b"\r\n\r\n" + msg)
                return
            break
        out = [f"HTTP/1.1 {status} {getattr(rbody, 'reason', '') or 'OK'}"]
        for k, v in rhead.items():
            if k.lower() not in ("connection", "transfer-encoding", "keep-alive"):
                out.append(f"{k}: {v}")
        out.append("Connection: close")
        conn.sendall(("\r\n".join(out) + "\r\n\r\n").encode("latin-1"))
        try:
            while True:
                chunk = rbody.read(65536)
                if not chunk:
                    break
                conn.sendall(chunk)
        finally:
            rbody.close()
    return handle
