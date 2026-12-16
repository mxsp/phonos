"""Phonos side of the links to paired Local Remote Workers (threads and sockets: production runs eventlet).

* **Link listener** (tunnel workers): ``127.0.0.1:<link port>`` → WebSocket to ``<tunnel URL>/phonos-link``
  (Cloudflare → cloudflared → the worker's bridge → its mutual-TLS port). The Docker CLI dials
  ``tcp://127.0.0.1:<link port>`` with the usual ``--tlsverify`` flags, so TLS runs end to end and Cloudflare
  only carries ciphertext.
* **Model forwarder** (every deployment on a worker): ``http://127.0.0.1:<forward port>`` → mutual TLS to the
  worker (directly on the LAN, or through the link listener) → ``CONNECT 127.0.0.1:<model port>``. Model
  containers on workers listen on the worker's localhost only, so model traffic is never plain on a network.
* **Opt-in:** tunnel links are dialled only when an admin allowed remote workers over the internet
  (lab setting ``remote_workers_allow_internet``, off by default).

Ports are kept in the worker record (``link_port``) and the deployment record (``forward_port``), so the
URLs stored for deployed models stay valid across restarts. ``ensure(db)`` is idempotent; it runs on
heartbeats, approvals, deploys and Model Library / Containers page loads.
"""
from __future__ import annotations

import errno
import logging
import select
import socket
import ssl
import threading
from typing import Any, Callable, Dict, Optional, Tuple
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

ALLOW_KEY = "remote_workers_allow_internet"
PORT_RANGE = (47100, 47999)
WS_PATH = "/phonos-link"
CONNECT_TIMEOUT = 15

_LOCK = threading.RLock()
_LISTENERS: Dict[str, "_Listener"] = {}          # "link:<tid>" | "fwd:<tid>:<model>" -> listener
_WORKERS: Dict[str, Dict[str, Any]] = {}          # tid -> live link config read by connection handlers
_PORT_KIND: Dict[int, Tuple[str, str]] = {}       # forward port -> (tid, "lan" | "tunnel")
_RESERVED: Dict[Tuple[str, str], Dict[str, int]] = {}  # (tid, model) -> {"forward_port", "host_port"} during a deploy
_ALLOW = {"value": False}


# --------------------------------------------------------------------------- opt-in
def allow_internet(db) -> bool:
    from .lab_accounts import get_lab_setting

    try:
        on = str(get_lab_setting(db, ALLOW_KEY, "0")).strip() in ("1", "true", "on", "yes")
    except Exception:  # noqa: BLE001
        on = False
    _ALLOW["value"] = on
    return on


def set_allow_internet(db, on: bool) -> bool:
    from .lab_accounts import set_lab_setting

    set_lab_setting(db, ALLOW_KEY, "1" if on else "0")
    db.commit()
    _ALLOW["value"] = bool(on)
    if not on:  # cut tunnel links (and, through ensure, the cloud GPUs' SSH links) at once
        with _LOCK:
            for key in [k for k in _LISTENERS if k.startswith("link:")]:
                _LISTENERS.pop(key).close()
    ensure(db)
    return bool(on)


# --------------------------------------------------------------------------- listeners
def _bind(port: int = 0) -> socket.socket:
    """Bind 127.0.0.1:<port>, or the first free port of PORT_RANGE when port is 0."""
    candidates = [port] if port else range(*PORT_RANGE)
    last: Optional[OSError] = None
    for p in candidates:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", p))
            s.listen(64)
            return s
        except OSError as exc:
            s.close()
            last = exc
            if port:
                break
    raise last or OSError(errno.EADDRINUSE, "no free port")


def free_port() -> int:
    s = _bind(0)
    p = s.getsockname()[1]
    s.close()
    return p


class _Listener(threading.Thread):
    def __init__(self, key: str, port: int, handler: Callable[[socket.socket], None]):
        super().__init__(daemon=True, name=f"remote-link {key}")
        self.key, self.handler = key, handler
        self.sock = _bind(port)
        self.port = self.sock.getsockname()[1]
        self.closed = False

    def run(self) -> None:
        while not self.closed:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                break
            threading.Thread(target=self._serve, args=(conn,), daemon=True, name=f"{self.key} conn").start()

    def _serve(self, conn: socket.socket) -> None:
        try:
            self.handler(conn)
        except Exception as exc:  # noqa: BLE001 - one bad connection must not stop the listener
            logger.info("Remote worker link %s: %s", self.key, exc)
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def close(self) -> None:
        self.closed = True
        try:
            self.sock.close()
        except OSError:
            pass


def _relay(a: socket.socket, b: socket.socket, idle: float = 3600.0) -> None:
    """Copy bytes both ways until one side closes (single thread; handles TLS-buffered data)."""
    socks = [a, b]
    peer = {a: b, b: a}
    while True:
        ready = [s for s in socks if isinstance(s, ssl.SSLSocket) and s.pending()]
        if not ready:
            ready, _, _ = select.select(socks, [], [], idle)
            if not ready:
                return
        for s in ready:
            try:
                data = s.recv(65536)
            except ssl.SSLWantReadError:
                continue
            except OSError:
                return
            if not data:
                return
            peer[s].sendall(data)


# --------------------------------------------------------------------------- upstreams
def _tunnel_ws_url(tunnel_url: str) -> str:
    u = urlparse(tunnel_url)
    scheme = "wss" if u.scheme == "https" else "ws"
    return f"{scheme}://{u.netloc}{WS_PATH}"


def _link_handler(tid: str) -> Callable[[socket.socket], None]:
    def handle(conn: socket.socket) -> None:
        import simple_websocket

        cfg = _WORKERS.get(tid) or {}
        if not _ALLOW["value"]:
            raise ConnectionError("internet links are not allowed on this server")
        if not cfg.get("tunnel_url"):
            raise ConnectionError("the worker has not reported a tunnel address yet")
        ws = simple_websocket.Client(_tunnel_ws_url(cfg["tunnel_url"]), receive_bytes=65536, ping_interval=25,
                                     max_message_size=16 * 1024 * 1024)
        done = threading.Event()

        def down() -> None:  # tunnel -> local
            try:
                while not done.is_set():
                    data = ws.receive(timeout=1)
                    if data is None:
                        continue
                    conn.sendall(data if isinstance(data, (bytes, bytearray)) else data.encode())
            except Exception:  # noqa: BLE001 - ConnectionClosed or socket error ends the relay
                pass
            finally:
                done.set()
                try:
                    conn.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

        t = threading.Thread(target=down, daemon=True)
        t.start()
        try:
            while not done.is_set():
                data = conn.recv(65536)
                if not data:
                    break
                ws.send(bytes(data))
        except OSError:
            pass
        finally:
            done.set()
            try:
                ws.close()
            except Exception:  # noqa: BLE001
                pass
            t.join(timeout=2)
    return handle


def open_tls(tid: str) -> ssl.SSLSocket:
    """Mutual-TLS connection to a worker's proxy: LAN direct, or through the local link listener."""
    from . import remote_workers as rw

    cfg = _WORKERS.get(tid)
    if not cfg:
        raise ConnectionError("unknown or unpaired worker")
    if cfg["link"] == "tunnel":
        lst = _LISTENERS.get(f"link:{tid}")
        if not lst:
            raise ConnectionError("tunnel link is not available (internet links not allowed, or no address yet)")
        raw = socket.create_connection(("127.0.0.1", lst.port), timeout=CONNECT_TIMEOUT)
    elif cfg["link"] == "ssh":
        if not _ALLOW["value"]:
            raise ConnectionError("internet links are not allowed on this server")
        if not cfg.get("link_port"):
            raise ConnectionError("the cloud GPU's SSH link has no local port")
        raw = socket.create_connection(("127.0.0.1", int(cfg["link_port"])), timeout=CONNECT_TIMEOUT)
    else:
        raw = socket.create_connection((cfg["address"], int(cfg["port"])), timeout=CONNECT_TIMEOUT)
    p = rw.ensure_client_identity()
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_verify_locations(cafile=str(rw.worker_ca_path(tid)))
    ctx.load_cert_chain(str(p["cert"]), str(p["key"]))
    tls = ctx.wrap_socket(raw, server_hostname="127.0.0.1")  # the worker's certificate always covers 127.0.0.1
    tls.settimeout(None)
    return tls


def _forward_handler(tid: str, host_port: int) -> Callable[[socket.socket], None]:
    def handle(conn: socket.socket) -> None:
        tls = open_tls(tid)
        try:
            tls.sendall(f"CONNECT 127.0.0.1:{host_port} HTTP/1.1\r\nHost: 127.0.0.1:{host_port}\r\n\r\n".encode())
            head = b""
            while b"\r\n\r\n" not in head:
                chunk = tls.recv(4096)
                if not chunk:
                    raise ConnectionError("worker closed the link")
                head += chunk
                if len(head) > 16384:
                    raise ConnectionError("bad answer from worker")
            first, _, extra = head.partition(b"\r\n\r\n")
            if b" 200 " not in first.split(b"\r\n", 1)[0] + b" ":
                # pass the worker's refusal on as an HTTP answer, so the caller sees why
                conn.sendall(head)
                return
            if extra:
                conn.sendall(extra)
            _relay(conn, tls)
        finally:
            try:
                tls.close()
            except OSError:
                pass
    return handle


# --------------------------------------------------------------------------- sync with the database
def _start(key: str, port: int, handler) -> Optional["_Listener"]:
    try:
        lst = _Listener(key, port, handler)
    except OSError as exc:
        logger.warning("Remote worker link %s: cannot listen on 127.0.0.1:%s (%s)", key, port, exc)
        return None
    lst.start()
    _LISTENERS[key] = lst
    return lst


def ensure(db) -> Dict[str, Any]:
    """Start/stop listeners so they match the paired workers and their deployments. Safe to call often."""
    from . import model_deploy as dep
    from . import remote_workers as rw

    allowed = allow_internet(db)
    workers = rw._get(db, rw.WORKERS_KEY, {})  # noqa: SLF001
    targets = {t["id"]: t for t in dep.list_targets(db) if t.get("kind") == "worker"}
    deployments = dep.list_deployments(db)
    want: Dict[str, Tuple[int, Callable]] = {}
    with _LOCK:
        _WORKERS.clear()
        _PORT_KIND.clear()
        for tid, t in targets.items():
            w = workers.get(tid) or {}
            link = w.get("link") if w.get("link") in ("tunnel", "ssh") else "lan"
            _WORKERS[tid] = {"link": link, "address": w.get("lan_address") or t.get("address"),
                             "port": int(w.get("port") or 2377), "tunnel_url": w.get("tunnel_url"),
                             "link_port": int(w.get("link_port") or 0)}
            if link == "tunnel" and allowed and w.get("link_port"):
                want[f"link:{tid}"] = (int(w["link_port"]), _link_handler(tid))
        want_kind: Dict[str, tuple] = {}
        fwds = [(d.get("target"), mid, d) for mid, d in deployments.items() if d.get("target") in targets]
        fwds += [(tid, mid, r) for (tid, mid), r in _RESERVED.items() if tid in targets]
        for tid, mid, d in fwds:
            if d.get("forward_port") and d.get("host_port", d.get("port")):
                k = f"fwd:{tid}:{mid}"
                want[k] = (int(d["forward_port"]), _forward_handler(tid, int(d.get("host_port") or d["port"])))
                want_kind[k] = (int(d["forward_port"]), (tid, _WORKERS[tid]["link"]))
        try:  # pool GPUs: their forwarder belongs to the VM record, because the pool frees the deployment record
            from . import cloud_pool as cp

            for vm in (cp._get(db, cp.VMS_KEY, {}) or {}).values():  # noqa: SLF001
                tid = vm.get("target_id")
                if tid not in targets:
                    continue
                for mid, spec in (vm.get("forward_ports") or {}).items():
                    host = int((spec or {}).get("host") or 0)
                    port = int((spec or {}).get("forward") or 0)
                    if host and port:
                        k = f"fwd:{tid}:{mid}"
                        want[k] = (port, _forward_handler(tid, host))
                        want_kind[k] = (port, (tid, _WORKERS[tid]["link"]))
        except Exception as exc:  # noqa: BLE001 - never fail every link over the pool
            logger.warning("Cloud GPU pool forwarders could not be updated: %s", exc)
        for key in [k for k in _LISTENERS if k not in want or _LISTENERS[k].port != want[k][0]]:
            _LISTENERS.pop(key).close()
        for key, (port, handler) in want.items():
            if key not in _LISTENERS:
                _start(key, port, handler)
            else:  # keep the socket, use the current config (new tunnel URL, moved model port)
                _LISTENERS[key].handler = handler
            if key in _LISTENERS and key in want_kind:
                p_num, kind_info = want_kind[key]
                _PORT_KIND[p_num] = kind_info
    try:  # SSH links of cloud GPUs (their -L ports are what "ssh" workers dial)
        from . import cloud_workers

        cloud_workers.sync(db, allowed)
    except Exception as exc:  # noqa: BLE001 - never fail the caller
        logger.warning("Cloud GPU links could not be updated: %s", exc)
    try:  # models deployed to FyreFly Cloud keep their local forwarder across restarts
        from . import fyrefly_cloud_client

        fyrefly_cloud_client.ensure_forwarders(db)
    except Exception as exc:  # noqa: BLE001
        logger.warning("FyreFly Cloud forwarders could not be updated: %s", exc)
    return status()


def reserve_forward(tid: str, model_id: str, host_port: int, forward_port: int = 0) -> int:
    """Forwarder for a deploy in progress (before its record exists). Returns the local port."""
    with _LOCK:
        key = f"fwd:{tid}:{model_id}"
        port = forward_port or (_LISTENERS[key].port if key in _LISTENERS else free_port())
        lst = _LISTENERS.get(key)
        if lst and lst.port != port:
            _LISTENERS.pop(key).close()
            lst = None
        if lst:
            lst.handler = _forward_handler(tid, host_port)
        else:
            lst = _start(key, port, _forward_handler(tid, host_port))
            if lst is None and forward_port:
                # Requested port was occupied by another process; fall back to a fresh free port.
                port = free_port()
                lst = _start(key, port, _forward_handler(tid, host_port))
            if lst is None:
                raise RuntimeError(f"Cannot open the local model forwarder on 127.0.0.1:{port}.")
        _RESERVED[(tid, model_id)] = {"forward_port": port, "host_port": host_port}
        link = (_WORKERS.get(tid) or {}).get("link", "lan")
        _PORT_KIND[port] = (tid, link)
        return port


def release_forward(tid: str, model_id: str) -> None:
    with _LOCK:
        _RESERVED.pop((tid, model_id), None)


def port_kind(port: Optional[int]) -> Optional[str]:
    """'lan' | 'tunnel' | 'ssh' when ``port`` is a forwarder to a remote worker (for data-location labels)."""
    if not port:
        return None
    hit = _PORT_KIND.get(int(port))
    return hit[1] if hit else None


def status() -> Dict[str, Any]:
    with _LOCK:
        return {"allow_internet": _ALLOW["value"],
                "listeners": {k: v.port for k, v in _LISTENERS.items()},
                "workers": {tid: {"link": c["link"], "tunnel_url": c.get("tunnel_url"),
                                  "link_up": f"link:{tid}" in _LISTENERS} for tid, c in _WORKERS.items()}}


def link_state(tid: str) -> Dict[str, Any]:
    cfg = _WORKERS.get(tid) or {}
    if cfg.get("link") == "ssh":
        return {"link": "ssh", "state": "blocked" if not _ALLOW["value"] else "managed"}
    if cfg.get("link") != "tunnel":
        return {"link": "lan"}
    if not _ALLOW["value"]:
        return {"link": "tunnel", "state": "blocked", "tunnel_url": cfg.get("tunnel_url")}
    if not cfg.get("tunnel_url"):
        return {"link": "tunnel", "state": "waiting"}
    return {"link": "tunnel", "state": "up" if f"link:{tid}" in _LISTENERS else "down",
            "tunnel_url": cfg.get("tunnel_url")}


def shutdown() -> None:
    try:
        from . import cloud_workers

        cloud_workers.shutdown()
    except Exception:  # noqa: BLE001
        pass
    with _LOCK:
        for key in list(_LISTENERS):
            _LISTENERS.pop(key).close()
        _WORKERS.clear()
        _PORT_KIND.clear()
        _RESERVED.clear()
