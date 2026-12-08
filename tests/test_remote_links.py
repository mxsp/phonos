"""Remote worker links: model traffic over the encrypted link (CONNECT), WebSocket bridge for Cloudflare
Tunnels, the explicit opt-in on both sides, Phonos's link manager / forwarders, labels and Containers API.

    .venv/bin/python -m pytest tests/test_remote_links.py -q
"""
import argparse
import asyncio
import os
import re
import subprocess
import sys
import tempfile
import threading
import urllib.request
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from phonos_app.helpers import model_deploy as dep  # noqa: E402
from phonos_app.helpers import model_location as loc  # noqa: E402
from phonos_app.helpers import remote_links  # noqa: E402
from phonos_app.helpers import remote_workers as rw  # noqa: E402
from tests.test_container_manager import _client, flask_app  # noqa: E402,F401
from tests.test_remote_workers import _pair_payload, app, data_dir, worker, worker_state  # noqa: E402,F401


@pytest.fixture(autouse=True)
def _fresh_links():
    remote_links.shutdown()
    remote_links._ALLOW["value"] = False  # noqa: SLF001
    yield
    remote_links.shutdown()


# --------------------------------------------------------------------------- worker: WebSocket framing
@pytest.mark.parametrize("size", [0, 10, 125, 126, 300, 65535, 70000])
def test_ws_frames_roundtrip(size):
    payload = os.urandom(size)

    async def run():
        reader = asyncio.StreamReader()
        reader.feed_data(worker.ws_frame(payload, 2, mask=True) + worker.ws_frame(b"x", 9))
        reader.feed_eof()
        src = worker._Buffered(reader)  # noqa: SLF001
        assert await worker.ws_read_frame(src) == (2, payload)
        assert await worker.ws_read_frame(src) == (9, b"x")

    asyncio.run(run())


# --------------------------------------------------------------------------- worker: explicit internet opt-in
def _targs(**kw):
    a = dict(tunnel="quick", allow_internet=True, tunnel_hostname=None, tunnel_token=None)
    a.update(kw)
    return argparse.Namespace(**a)


def test_tunnel_needs_explicit_opt_in(worker_state, monkeypatch):
    worker.ensure_internet_consent(_targs(tunnel="off", allow_internet=False), worker_state)  # LAN: nothing asked
    with pytest.raises(SystemExit, match="--allow-internet"):
        worker.ensure_internet_consent(_targs(allow_internet=False), worker_state)
    with pytest.raises(SystemExit, match="tunnel-hostname"):
        worker.ensure_internet_consent(_targs(tunnel="named"), worker_state)
    # no terminal: never opens a tunnel without a recorded confirmation
    monkeypatch.setattr(sys, "stdin", type("S", (), {"isatty": lambda self: False})())
    with pytest.raises(SystemExit, match="confirmation in a terminal"):
        worker.ensure_internet_consent(_targs(), worker_state)
    # terminal: only the exact word opens it, and the consent is recorded (and re-used)
    monkeypatch.setattr(sys, "stdin", type("S", (), {"isatty": lambda self: True})())
    monkeypatch.setattr("builtins.input", lambda _p="": "yes")
    with pytest.raises(SystemExit, match="Not confirmed"):
        worker.ensure_internet_consent(_targs(), worker_state)
    monkeypatch.setattr("builtins.input", lambda _p="": "ALLOW")
    worker.ensure_internet_consent(_targs(), worker_state)
    assert (worker_state / worker.CONSENT_FILE).exists()
    monkeypatch.setattr("builtins.input", lambda _p="": pytest.fail("asked again"))
    worker.ensure_internet_consent(_targs(), worker_state)
    # a different tunnel (named, other host) needs its own confirmation
    monkeypatch.setattr(sys, "stdin", type("S", (), {"isatty": lambda self: False})())
    with pytest.raises(SystemExit):
        worker.ensure_internet_consent(_targs(tunnel="named", tunnel_hostname="w.example.org", tunnel_token="t"), worker_state)
    assert worker.status_info(worker_state)["internet_link"]["mode"] == "quick"


def test_status_output_is_consistent(worker_state, capsys):
    st = worker.State(worker_state)
    st.data = {"server_url": "http://p:5041", "server_ca_pem": "PEM", "token": "T", "worker_id": "w-1", "name": "box", "port": 2377}
    st.save()
    assert worker.main(["--status", "--state-dir", str(worker_state)]) == 0
    out = capsys.readouterr().out
    assert "Paired with" in out and "Not paired" not in out and "T\n" not in out
    st.forget()
    assert worker.main(["--status", "--state-dir", str(worker_state)]) == 1
    assert "Not paired" in capsys.readouterr().out


# --------------------------------------------------------------------------- the worker side, in a thread
class WorkerSide:
    """Fake Docker (unix socket) + a model HTTP server + the real mTLS proxy and WebSocket bridge."""

    def __init__(self, state_dir: Path, client_ca_pem: str, model_running: bool = True):
        self.state, self.client_ca, self.model_running = state_dir, client_ca_pem, model_running
        self.sock = os.path.join(tempfile.mkdtemp(prefix="lrw"), "d.sock")
        self.loop = asyncio.new_event_loop()
        self.ready = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        assert self.ready.wait(10)

    def _run(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_until_complete(self._start())
        self.ready.set()
        self.loop.run_forever()

    async def _start(self):
        self.model = await asyncio.start_server(self._model, "127.0.0.1", 0)
        self.model_port = self.model.sockets[0].getsockname()[1]
        self.docker = await asyncio.start_unix_server(self._docker, path=self.sock)
        worker.ensure_ca(self.state)
        cert, key = worker.ensure_server_cert(self.state, [])
        ctx = worker.make_server_ssl(cert, key, self.client_ca)
        self.proxy = await asyncio.start_server(worker.DockerProxy("unix://" + self.sock).handle, "127.0.0.1", 0, ssl=ctx)
        self.tls_port = self.proxy.sockets[0].getsockname()[1]
        self.bridge = await asyncio.start_server(worker.WSBridge(self.tls_port).handle, "127.0.0.1", 0)
        self.bridge_port = self.bridge.sockets[0].getsockname()[1]

    async def _model(self, reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 11\r\nConnection: close\r\n\r\nmodel-hello")
        await writer.drain()
        writer.close()

    async def _docker(self, reader, writer):
        head = await reader.readuntil(b"\r\n\r\n")
        path = head.split(b" ")[1].decode()
        if path.startswith("/containers/json"):
            rows = ([{"Names": ["/phonos-model-x"], "State": "running", "Labels": {"phonos.model": "x"},
                      "Ports": [{"IP": "127.0.0.1", "PrivatePort": 8000, "PublicPort": self.model_port, "Type": "tcp"}]}]
                    if self.model_running else [])
            body = __import__("json").dumps(rows).encode()
        else:
            body = b"OK"
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nConnection: close\r\n\r\n" % len(body) + body)
        await writer.drain()
        writer.close()

    def stop(self):
        self.loop.call_soon_threadsafe(self.loop.stop)


def _raw(port, data: bytes) -> bytes:
    import socket

    with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
        s.sendall(data)
        out = b""
        while True:
            chunk = s.recv(65536)
            if not chunk:
                return out
            out += chunk


def test_connect_reaches_only_running_model_ports(data_dir, worker_state):
    side = WorkerSide(worker_state, rw.server_ca_pem())
    try:
        async def run():
            srv = await asyncio.start_server(worker.DockerProxy("unix://" + side.sock).handle, "127.0.0.1", 0)
            port = srv.sockets[0].getsockname()[1]
            loop = asyncio.get_running_loop()
            ok = await loop.run_in_executor(None, _raw, port, f"CONNECT 127.0.0.1:{side.model_port} HTTP/1.1\r\n\r\n"
                                            "GET /v1/health/ready HTTP/1.1\r\nHost: x\r\n\r\n".encode())
            assert ok.startswith(b"HTTP/1.1 200 Connection Established") and ok.endswith(b"model-hello")
            denied = await loop.run_in_executor(None, _raw, port, b"CONNECT 127.0.0.1:22 HTTP/1.1\r\n\r\n")
            assert b" 403 " in denied.split(b"\r\n")[0]
            other = await loop.run_in_executor(None, _raw, port, b"CONNECT 10.0.0.5:80 HTTP/1.1\r\n\r\n")
            assert b" 403 " in other.split(b"\r\n")[0]
            srv.close()
        asyncio.run(run())
    finally:
        side.stop()


# --------------------------------------------------------------------------- Phonos: opt-in gate
def test_phonos_refuses_internet_workers_until_allowed(app, data_dir, worker_state):
    anon, admin = _client(app, None), _client(app, 1)
    ca = worker.ensure_ca(worker_state)
    r = anon.post("/api/remote-workers/v1/pair", json=_pair_payload(ca, link="tunnel", tunnel_mode="quick"))
    assert r.status_code == 403 and "internet" in r.get_json()["message"]
    r = anon.post("/api/remote-workers/v1/pair", json=_pair_payload(ca), environ_base={"REMOTE_ADDR": "8.8.8.8"})
    assert r.status_code == 403  # a LAN-mode request from a public address is an internet worker too
    assert anon.post("/api/remote-workers/v1/pair", json=_pair_payload(ca),
                     environ_base={"REMOTE_ADDR": "192.168.1.20"}).status_code == 201

    assert _client(app, 2).put("/api/admin/remote-workers/allow-internet", json={"allow": True}).status_code == 403
    assert admin.put("/api/admin/remote-workers/allow-internet", json={"allow": "yes"}).status_code == 400
    assert admin.put("/api/admin/remote-workers/allow-internet", json={"allow": True}).get_json()["allow_internet"] is True
    r = anon.post("/api/remote-workers/v1/pair", json=_pair_payload(ca, link="tunnel", tunnel_mode="quick"))
    assert r.status_code == 201
    pending = admin.get("/api/admin/remote-workers").get_json()
    assert pending["allow_internet"] is True and pending["pending"][-1]["link"] == "tunnel"


def _pair(app, worker_state, monkeypatch=None, **kw):
    anon, admin = _client(app, None), _client(app, 1)
    p = anon.post("/api/remote-workers/v1/pair", json=_pair_payload(worker.ensure_ca(worker_state), **kw),
                  environ_base={"REMOTE_ADDR": "127.0.0.1"}).get_json()
    t = admin.post(f"/api/admin/remote-workers/requests/{p['request_id']}/approve", json={}).get_json()["target"]
    token = anon.get(f"/api/remote-workers/v1/pair/{p['request_id']}", headers={"X-Pair-Secret": p["poll_secret"]}).get_json()["token"]
    return t, token


def _http(url):
    with urllib.request.urlopen(url, timeout=10) as r:
        return r.read()


# --------------------------------------------------------------------------- Phonos ↔ worker through the tunnel stand-in
def test_tunnel_link_carries_docker_and_model_traffic(app, data_dir, worker_state, monkeypatch):
    side = WorkerSide(worker_state, rw.server_ca_pem())
    try:
        # the WebSocket bridge stands in for Cloudflare (production only accepts https:// tunnel URLs)
        monkeypatch.setattr(rw, "_TUNNEL_URL_RE", re.compile(r"^https?://127\.0\.0\.1:\d+$"))
        admin, anon = _client(app, 1), _client(app, None)
        admin.put("/api/admin/remote-workers/allow-internet", json={"allow": True})
        tunnel_url = f"http://127.0.0.1:{side.bridge_port}"
        t, token = _pair(app, worker_state, link="tunnel", tunnel_mode="quick", port=side.tls_port, tunnel_url=tunnel_url)
        assert t["docker_host"].startswith("tcp://127.0.0.1:")  # the Docker CLI goes into the local link listener
        hb = anon.post("/api/remote-workers/v1/heartbeat", headers={"Authorization": "Bearer " + token},
                       json={"addresses": ["192.168.1.20"], "port": side.tls_port, "link": "tunnel",
                             "tunnel_mode": "quick", "tunnel_url": tunnel_url})
        assert hb.status_code == 200 and hb.get_json()["link"] == "tunnel"
        st = remote_links.status()
        assert st["workers"][t["id"]]["link_up"] is True

        # Docker API over mutual TLS, inside the WebSocket
        tls = remote_links.open_tls(t["id"])
        tls.sendall(b"GET /_ping HTTP/1.1\r\nHost: docker\r\n\r\n")
        data = b""
        while True:
            chunk = tls.recv(4096)
            if not chunk:
                break
            data += chunk
        tls.close()
        assert data.startswith(b"HTTP/1.1 200") and data.endswith(b"OK")

        # a deployment on the worker gets a local forwarder: model traffic → link → CONNECT → model
        with app.app_context():
            from phonos_app.helpers.database import get_db
            fwd = remote_links.free_port()
            dep._save_deployment(get_db(), "x", {"target": t["id"], "port": side.model_port, "forward_port": fwd,  # noqa: SLF001
                                                 "status": "running", "container": "phonos-model-x"})
            remote_links.ensure(get_db())
            assert _http(f"http://127.0.0.1:{fwd}/v1/health/ready") == b"model-hello"
            # data-location label: over the internet, data leaves the network
            assert loc._host_kind(f"http://127.0.0.1:{fwd}/predict") == "tunnel"  # noqa: SLF001
            assert loc.resolve_custom_run_location(f"http://127.0.0.1:{fwd}/predict")["data_leaves"] is True
            machines = rw.remote_machines(get_db())["machines"]
            assert machines[0]["link"] == "tunnel" and machines[0]["link_state"] == "up"

        # turning the Phonos-side opt-in off cuts the tunnel at once
        admin.put("/api/admin/remote-workers/allow-internet", json={"allow": False})
        with pytest.raises(ConnectionError):
            remote_links.open_tls(t["id"])
        with app.app_context():
            from phonos_app.helpers.database import get_db
            assert rw.worker_status(get_db())[t["id"]]["link_state"] == "blocked"
    finally:
        side.stop()


def test_lan_link_forwards_models_without_a_tunnel(app, data_dir, worker_state):
    side = WorkerSide(worker_state, rw.server_ca_pem())
    try:
        t, token = _pair(app, worker_state, port=side.tls_port)
        assert t["docker_host"] == f"tcp://127.0.0.1:{side.tls_port}"  # LAN: dialled directly
        with app.app_context():
            from phonos_app.helpers.database import get_db
            fwd = remote_links.free_port()
            dep._save_deployment(get_db(), "x", {"target": t["id"], "port": side.model_port, "forward_port": fwd,  # noqa: SLF001
                                                 "status": "running"})
            remote_links.ensure(get_db())
            assert _http(f"http://127.0.0.1:{fwd}/") == b"model-hello"
            assert loc._host_kind(f"http://127.0.0.1:{fwd}/") == "lan"  # noqa: SLF001
            assert loc.resolve_custom_run_location(f"http://127.0.0.1:{fwd}/")["data_leaves"] is False
            # the model stopped: the worker refuses CONNECT, Phonos passes the refusal on
            side.model_running = False
            with pytest.raises(urllib.error.HTTPError) as ei:
                _http(f"http://127.0.0.1:{fwd}/")
            assert ei.value.code == 403
            # removing the deployment closes its forwarder
            dep._save_deployment(get_db(), "x", None)  # noqa: SLF001
            remote_links.ensure(get_db())
            assert f"fwd:{t['id']}:x" not in remote_links.status()["listeners"]
            assert loc._host_kind(f"http://127.0.0.1:{fwd}/") == "local"  # noqa: SLF001
    finally:
        side.stop()


# --------------------------------------------------------------------------- deploy wiring
def test_deploy_to_worker_binds_localhost_and_uses_a_forwarder(app, data_dir, worker_state):
    t, _ = _pair(app, worker_state)
    with app.app_context(), patch.object(dep, "_run_deploy") as run, \
            patch.object(dep.threading, "Thread", side_effect=lambda target, name, args, kwargs, daemon: type(
                "T", (), {"start": lambda self: target(*args, **kwargs)})()):
        from phonos_app.helpers.database import get_db
        dep.start_deploy(app, get_db(), "esm2", t["id"], expose_lan=True, use_gpu=None, port=None, actor_id=1)
    args, kwargs = run.call_args
    assert args[4] is False  # expose_lan: the model listens on the worker's 127.0.0.1 only
    assert kwargs["forward_port"] and f"fwd:{t['id']}:esm2" in remote_links.status()["listeners"]
    remote_links.release_forward(t["id"], "esm2")


def test_scan_never_probes_worker_addresses(app, data_dir, worker_state):
    t, _ = _pair(app, worker_state)
    with app.app_context(), patch.object(dep, "probe_status", return_value=(None, {})) as probe, \
            patch.object(dep, "docker_ps", return_value=[]) as ps:
        from phonos_app.helpers.database import get_db
        dep.scan(get_db())
    assert not any(t["address"] in c.args[0] for c in probe.call_args_list if t["address"] != "127.0.0.1")
    assert all(c.args[0].get("kind") != "worker" for c in ps.call_args_list)


# --------------------------------------------------------------------------- Containers → Remote workers
def test_containers_api_lists_and_manages_worker_containers(app, data_dir, worker_state):
    t, _ = _pair(app, worker_state)
    admin = _client(app, 1)
    rows = [{"name": "phonos-model-esm2", "model_id": "esm2", "state": "running", "status": "Up 5 minutes",
             "host_port": 8101, "lan": False}]
    with patch.object(dep, "docker_ps", return_value=rows):
        data = admin.get("/api/admin/remote-workers/containers").get_json()
    w = data["workers"][0]
    assert w["id"] == t["id"] and w["online"] and w["link"] == "lan"
    assert w["containers"][0]["name"] == "phonos-model-esm2" and w["containers"][0]["deployed"] is False
    assert _client(app, 2).get("/api/admin/remote-workers/containers").status_code == 403

    done = subprocess.CompletedProcess([], 0, "", "")
    with patch("phonos_app.routes.api_remote_workers.subprocess.run", return_value=done) as run:
        r = admin.post(f"/api/admin/remote-workers/{t['id']}/containers/phonos-model-esm2/stop")
    assert r.status_code == 200
    cmd = run.call_args.args[0]
    assert "--tlsverify" in cmd and cmd[-2:] == ["stop", "phonos-model-esm2"]
    assert admin.post(f"/api/admin/remote-workers/{t['id']}/containers/postgres/stop").status_code == 404
    assert admin.post(f"/api/admin/remote-workers/{t['id']}/containers/phonos-model-esm2/exec").status_code == 404
    assert admin.post("/api/admin/remote-workers/w-00000000/containers/phonos-model-esm2/stop").status_code == 404
    assert _client(app, 2).post(f"/api/admin/remote-workers/{t['id']}/containers/phonos-model-esm2/stop").status_code == 403
