"""Local Remote Workers: pairing routes, Docker TLS flags, the worker's Docker filter and mTLS proxy.

    .venv/bin/python -m pytest tests/test_remote_workers.py -q
"""
import asyncio
import importlib.util
import json
import os
import ssl
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from phonos_app.helpers import model_deploy as dep  # noqa: E402
from phonos_app.helpers import remote_workers as rw  # noqa: E402
from tests.test_container_manager import _client, flask_app  # noqa: E402,F401


def _load_worker():
    spec = importlib.util.spec_from_file_location("phonos_local_worker", ROOT / "phonos_local_worker.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


worker = _load_worker()


@pytest.fixture()
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("PHONOS_DATA_DIR", str(tmp_path / "data"))
    return tmp_path / "data"


@pytest.fixture()
def app(flask_app):  # noqa: F811
    """The shared test app with no pairing requests, workers or extra deploy targets left from other tests."""
    from phonos_app.helpers.database import get_db
    from phonos_app.helpers.lab_accounts import set_lab_setting

    def clear():
        with flask_app.app_context():
            db = get_db()
            for key, empty in ((rw.REQUESTS_KEY, "{}"), (rw.WORKERS_KEY, "{}"), ("model_targets", "[]"),
                               ("model_deployments", "{}")):
                set_lab_setting(db, key, empty)
            db.commit()

    clear()
    yield flask_app
    clear()


@pytest.fixture()
def worker_state(tmp_path):
    d = tmp_path / "worker"
    d.mkdir()
    return d


def _pair_payload(ca_pem, **kw):
    body = {"name": "gpu-box", "hostname": "gpu-box", "os": "Linux 6.1", "port": 2377,
            "addresses": ["192.168.1.20"], "ca_pem": ca_pem,
            "docker": {"available": True, "version": "29.1", "cpus": 16, "ram_gb": 64.0, "gpu_runtime": True}}
    body.update(kw)
    return body


# --------------------------------------------------------------------------- pairing code
def test_pairing_code_is_identical_on_both_sides():
    a = worker.pairing_code("WORKER", "SERVER", "rid1")
    assert a == rw.pairing_code("WORKER", "SERVER", "rid1")
    assert len(a) == 6 and a.isdigit()
    assert a != rw.pairing_code("WORKER2", "SERVER", "rid1")  # swapping a certificate changes the code
    assert a != rw.pairing_code("WORKER", "SERVER", "rid2")


def test_pick_address_prefers_where_the_request_came_from():
    assert rw.pick_address(["10.0.0.5", "192.168.1.20"], "192.168.1.20") == "192.168.1.20"
    assert rw.pick_address(["10.0.0.5"], "::ffff:10.0.0.5") == "10.0.0.5"
    assert rw.pick_address(["192.168.1.20"], "127.0.0.1") == "127.0.0.1"   # worker on the Phonos box
    assert rw.pick_address(["192.168.1.20"], "172.17.0.1") == "192.168.1.20"  # NAT in between


# --------------------------------------------------------------------------- routes
def test_full_pairing_flow(app, data_dir, worker_state):
    ca_pem = worker.ensure_ca(worker_state)
    anon = _client(app, None)

    hello = anon.get("/api/remote-workers/v1/hello").get_json()
    assert hello["service"] == worker.SERVICE_ID and hello["server_id"]

    r = anon.post("/api/remote-workers/v1/pair", json=_pair_payload(ca_pem),
                  environ_base={"REMOTE_ADDR": "192.168.1.20"})
    assert r.status_code == 201
    p = r.get_json()
    assert p["server_id"] == hello["server_id"] and "BEGIN CERTIFICATE" in p["server_ca_pem"]
    code = worker.pairing_code(ca_pem, p["server_ca_pem"], p["request_id"])

    # not approved yet; wrong secret is refused
    assert anon.get(f"/api/remote-workers/v1/pair/{p['request_id']}",
                    headers={"X-Pair-Secret": p["poll_secret"]}).get_json() == {"state": "pending"}
    assert anon.get(f"/api/remote-workers/v1/pair/{p['request_id']}",
                    headers={"X-Pair-Secret": "nope"}).status_code == 404

    # admin sees the request with the same code and the Model Library page lists it
    admin = _client(app, 1)
    pending = admin.get("/api/admin/remote-workers").get_json()["pending"]
    assert [x["code"] for x in pending] == [code]
    assert "ca_pem" not in pending[0] and "secret_hash" not in pending[0]
    with patch.object(dep, "reconcile_deployments", return_value={}):
        lib = admin.get("/api/admin/models").get_json()
    assert lib["remote_worker_requests"][0]["id"] == p["request_id"]

    # pairing endpoints for admins need an admin
    assert _client(app, 2).post(f"/api/admin/remote-workers/requests/{p['request_id']}/approve").status_code == 403

    t = admin.post(f"/api/admin/remote-workers/requests/{p['request_id']}/approve", json={}).get_json()["target"]
    assert t["kind"] == "worker" and t["docker_host"] == "tcp://192.168.1.20:2377" and t["address"] == "192.168.1.20"
    assert rw.worker_ca_path(t["id"]).read_text().strip() == ca_pem.strip()

    # token handed out exactly once
    st = anon.get(f"/api/remote-workers/v1/pair/{p['request_id']}", headers={"X-Pair-Secret": p["poll_secret"]}).get_json()
    assert st["state"] == "approved" and st["worker_id"] == t["id"] and st["token"]
    again = anon.get(f"/api/remote-workers/v1/pair/{p['request_id']}", headers={"X-Pair-Secret": p["poll_secret"]}).get_json()
    assert "token" not in again
    token = st["token"]

    # it is now a deploy target, online
    with app.app_context():
        from phonos_app.helpers.database import get_db
        targets = rw.annotate_targets(get_db(), dep.list_targets(get_db()))
    wt = next(x for x in targets if x["id"] == t["id"])
    assert wt["worker"]["online"] is True and wt["worker"]["docker"]["gpu_runtime"] is True

    # heartbeat with a new address moves the target
    hb = anon.post("/api/remote-workers/v1/heartbeat", json={"addresses": ["192.168.1.77"], "port": 2400},
                   headers={"Authorization": "Bearer " + token}, environ_base={"REMOTE_ADDR": "192.168.1.77"})
    assert hb.status_code == 200 and hb.get_json()["address_changed"] is True
    with app.app_context():
        from phonos_app.helpers.database import get_db
        moved = dep.get_target(get_db(), t["id"])
    assert moved["docker_host"] == "tcp://192.168.1.77:2400"
    assert anon.post("/api/remote-workers/v1/heartbeat", json={},
                     headers={"Authorization": "Bearer wrong"}).status_code == 401

    # Worker Oversight lists it as a remote machine
    stats = admin.get("/api/admin/stats").get_json()
    assert stats["remote_machines"]["machines"][0]["id"] == t["id"]
    assert stats["execution_summary"]["remote_workers_total"] == 1
    with app.app_context():
        from phonos_app.helpers.database import get_db
        machines = rw.remote_machines(get_db())["machines"]
    assert machines[0]["name"] == "gpu-box" and machines[0]["online"]

    # removing the machine revokes it: certificate gone, heartbeat refused
    assert admin.delete(f"/api/admin/model-targets/{t['id']}").get_json()["status"] == "success"
    assert not rw.worker_ca_path(t["id"]).exists()
    assert anon.post("/api/remote-workers/v1/heartbeat", json={},
                     headers={"Authorization": "Bearer " + token}).status_code == 401


def test_reject_and_bad_requests(app, data_dir, worker_state):
    anon = _client(app, None)
    ca_pem = worker.ensure_ca(worker_state)
    assert anon.post("/api/remote-workers/v1/pair", json=_pair_payload("garbage")).status_code == 400
    assert anon.post("/api/remote-workers/v1/pair", json=_pair_payload(ca_pem, port=80)).status_code == 400
    leaf = (worker_state / "server.pem")
    worker.ensure_server_cert(worker_state, ["192.168.1.20"])
    assert anon.post("/api/remote-workers/v1/pair", json=_pair_payload(leaf.read_text())).status_code == 400  # not a CA
    key_pem = (worker_state / "worker-ca.key").read_text()
    assert anon.post("/api/remote-workers/v1/pair", json=_pair_payload(key_pem + ca_pem)).status_code == 400

    p = anon.post("/api/remote-workers/v1/pair", json=_pair_payload(ca_pem, name="<b>x</b>")).get_json()
    admin = _client(app, 1)
    assert "<" not in admin.get("/api/admin/remote-workers").get_json()["pending"][0]["name"]
    assert admin.post(f"/api/admin/remote-workers/requests/{p['request_id']}/reject").status_code == 200
    st = anon.get(f"/api/remote-workers/v1/pair/{p['request_id']}", headers={"X-Pair-Secret": p["poll_secret"]}).get_json()
    assert st == {"state": "rejected"}
    assert admin.post(f"/api/admin/remote-workers/requests/{p['request_id']}/approve").status_code == 404


def test_pending_cap_and_expiry(app, data_dir, tmp_path):
    anon = _client(app, None)
    for i in range(rw.MAX_PENDING):
        d = tmp_path / f"w{i}"
        d.mkdir()
        assert anon.post("/api/remote-workers/v1/pair", json=_pair_payload(worker.ensure_ca(d))).status_code == 201
    d = tmp_path / "wx"
    d.mkdir()
    ca = worker.ensure_ca(d)
    assert anon.post("/api/remote-workers/v1/pair", json=_pair_payload(ca)).status_code == 429
    with patch.object(rw, "_now", return_value=time.time() + rw.REQUEST_TTL + 5):
        assert anon.post("/api/remote-workers/v1/pair", json=_pair_payload(ca)).status_code == 201


def test_same_worker_repairing_replaces_its_request(app, data_dir, worker_state):
    anon = _client(app, None)
    ca = worker.ensure_ca(worker_state)
    anon.post("/api/remote-workers/v1/pair", json=_pair_payload(ca))
    anon.post("/api/remote-workers/v1/pair", json=_pair_payload(ca))
    assert len(_client(app, 1).get("/api/admin/remote-workers").get_json()["pending"]) == 1


def test_setup_scripts_know_the_server(app):
    c = _client(app, None)
    sh = c.get("/api/remote-workers/v1/setup.sh", base_url="http://192.168.1.10:5041")
    assert sh.status_code == 200 and "phonos-worker.sh" in sh.headers["Content-Disposition"]
    assert 'PHONOS_URL_DEFAULT="http://192.168.1.10:5041"' in sh.get_data(as_text=True)
    ps = c.get("/api/remote-workers/v1/setup.ps1", base_url="http://192.168.1.10:5041").get_data(as_text=True)
    assert '$PhonosUrlDefault = "http://192.168.1.10:5041"' in ps
    # a forged Host header never lands inside the script
    evil = c.get("/api/remote-workers/v1/setup.sh", headers={"Host": 'x";rm -rf ~;"'}).get_data(as_text=True)
    assert "rm -rf ~" not in evil and 'PHONOS_URL_DEFAULT="__PHONOS_URL__"' in evil
    assert c.get("/api/remote-workers/v1/setup.bat").status_code == 404


def test_worker_status_never_shows_secrets(worker_state, data_dir):
    st = worker.State(worker_state)
    st.data = {"server_url": "http://p:5041", "server_ca_pem": "PEM", "token": "SECRET-TOKEN", "worker_id": "w-1",
               "name": "box", "port": 2377}
    st.save()
    worker.ensure_server_cert(worker_state, ["192.168.1.20"])
    info = worker.status_info(worker_state)
    assert info["paired"] and info["server_url"] == "http://p:5041" and "192.168.1.20" in info["cert_ips"]
    assert "SECRET-TOKEN" not in json.dumps(info) and "PEM" not in json.dumps(info)
    assert worker.status_info(worker_state / "missing")["paired"] is False


def test_script_download(app):
    r = _client(app, None).get("/api/remote-workers/v1/script")
    assert r.status_code == 200 and b"Phonos Local Remote Worker" in r.data


# --------------------------------------------------------------------------- Docker CLI flags
def test_docker_cli_gets_tls_flags_only_for_workers(data_dir):
    w = {"id": "w-0123abcd", "name": "box", "docker_host": "tcp://192.168.1.20:2377", "address": "192.168.1.20", "kind": "worker"}
    cmd = dep._docker(w, "ps")
    assert cmd[1:3] == ["--tlsverify", "--tlscacert"] and cmd[3].endswith("w-0123abcd/ca.pem")
    assert cmd[-3:] == ["-H", "tcp://192.168.1.20:2377", "ps"]
    assert "--tlsverify" not in dep._docker({"id": "t-1", "docker_host": "ssh://u@h"}, "ps")
    assert dep._docker(dep.LOCAL_TARGET, "ps")[1:] == ["ps"]
    with patch("phonos_app.helpers.model_catalog._run_with_err", return_value=(None, "connection refused")) as run, \
            patch("shutil.which", return_value="/usr/bin/docker"):
        info = dep.target_docker_info(w)
    assert "--tlsverify" in run.call_args[0][0] and "phonos_local_worker.py" in info["detail"]


def test_worker_ids_cannot_escape_the_cert_dir(data_dir):
    with pytest.raises(ValueError):
        rw.worker_ca_path("../../etc")


# --------------------------------------------------------------------------- worker: Docker API filter
@pytest.mark.parametrize("method, target, ok", [
    ("GET", "/_ping", True), ("HEAD", "/v1.47/_ping", True), ("GET", "/v1.47/info", True),
    ("POST", "/v1.47/build?t=phonos/model-x", True), ("POST", "/session", True), ("POST", "/grpc", True),
    ("POST", "/v1.47/images/create?fromImage=python", True), ("GET", "/v1.47/containers/json?all=1", True),
    ("POST", "/v1.47/containers/create?name=phonos-model-esm2", True),
    ("POST", "/v1.47/containers/create?name=evil", False),
    ("POST", "/v1.47/containers/phonos-model-esm2/start", True),
    ("DELETE", "/v1.47/containers/phonos-model-esm2?force=1", True),
    ("POST", "/v1.47/containers/phonos-model-esm2/exec", False),
    ("POST", "/v1.47/containers/phonos-model-esm2/attach", False),
    ("POST", "/v1.47/exec/abc/start", False), ("POST", "/v1.47/swarm/init", False),
    ("POST", "/v1.47/plugins/pull", False), ("POST", "/v1.47/containers/prune", False),
    ("DELETE", "/v1.47/volumes/phonos-model-esm2-cache", True), ("DELETE", "/v1.47/volumes/home", False),
    ("GET", "/v1.47/containers/../exec/x/json", False),
    ("GET", "/v1.47/images/phonos/model-esm2:latest/json", True),
])
def test_policy_table(method, target, ok):
    assert worker.check_request(method, target).allowed is ok


def _create(**hc):
    return {"Image": "phonos/model-esm2", "Labels": {"phonos.model": "esm2"}, "HostConfig": hc}


@pytest.mark.parametrize("body, ok", [
    (_create(PortBindings={"8000/tcp": [{"HostIp": "0.0.0.0", "HostPort": "8101"}]}), False),  # model ports stay local
    (_create(PortBindings={"8000/tcp": [{"HostIp": "", "HostPort": "8101"}]}), False),
    (_create(PublishAllPorts=True), False),
    (_create(Binds=["phonos-model-esm2-cache:/cache"], PortBindings={"8000/tcp": [{"HostIp": "127.0.0.1", "HostPort": "8101"}]},
             Memory=1 << 30, ExtraHosts=["host.docker.internal:host-gateway"], RestartPolicy={"Name": "no"},
             DeviceRequests=[{"Driver": "", "Count": -1, "Capabilities": [["gpu"]]}]), True),
    ({"Image": "x", "Labels": {}, "HostConfig": {}}, False),
    (_create(Privileged=True), False),
    (_create(Binds=["/:/host"]), False),
    (_create(Binds=["/var/run/docker.sock:/var/run/docker.sock"]), False),
    (_create(Mounts=[{"Type": "bind", "Source": "/etc", "Target": "/x"}]), False),
    (_create(NetworkMode="host"), False), (_create(PidMode="host"), False),
    (_create(IpcMode="container:abc"), False), (_create(CapAdd=["SYS_ADMIN"]), False),
    (_create(Devices=[{"PathOnHost": "/dev/sda"}]), False),
    (_create(SecurityOpt=["seccomp=unconfined"]), False), (_create(SecurityOpt=["no-new-privileges"]), True),
    (_create(DeviceRequests=[{"Driver": "", "Capabilities": [["compute"]]}]), False),
    (_create(Runtime="sysbox"), False),
])
def test_container_create_rules(body, ok):
    assert (worker.check_container_create(body) is None) is ok


# --------------------------------------------------------------------------- worker: real mTLS proxy
async def _fake_docker(sock_path):
    seen = []

    async def handle(reader, writer):
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = await reader.read(4096)
            if not chunk:
                break
            head += chunk
        line = head.split(b"\r\n", 1)[0].decode()
        seen.append(line)
        path = line.split()[1]
        if path.endswith("/containers/phonos-model-a/json"):
            body = {"Config": {"Labels": {"phonos.model": "a"}}}
        elif path.endswith("/containers/other/json"):
            body = {"Config": {"Labels": {}}}
        else:
            body = {"ok": True, "path": path, "conn_close": b"connection: close" in head.lower()}
        data = json.dumps(body).encode()
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: %d\r\nConnection: close\r\n\r\n" % len(data) + data)
        await writer.drain()
        writer.close()

    server = await asyncio.start_unix_server(handle, path=str(sock_path))
    return server, seen


async def _request(port, ctx, raw):
    reader, writer = await asyncio.open_connection("127.0.0.1", port, ssl=ctx, server_hostname="127.0.0.1")
    writer.write(raw)
    await writer.drain()
    data = await asyncio.wait_for(reader.read(-1), 5)
    writer.close()
    return data


def test_docker_call_reads_content_length_without_waiting_for_eof():
    async def run():
        reader = asyncio.StreamReader()
        body = b'{"ok": true}'
        reader.feed_data(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\nConnection: keep-alive\r\n\r\n" % len(body) + body)
        data = await asyncio.wait_for(worker._read_http_response(reader), 1)
        assert data.endswith(body)
    asyncio.run(run())


def test_docker_proxy_reports_container_check_timeout_as_502(monkeypatch):
    async def run():
        proxy = worker.DockerProxy("unix:///nonexistent")

        async def fail(_ident):
            raise asyncio.TimeoutError()

        monkeypatch.setattr(proxy, "_is_model_container", fail)
        srv = await asyncio.start_server(proxy.handle, "127.0.0.1", 0)
        port = srv.sockets[0].getsockname()[1]
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(b"POST /v1.47/containers/phonos-model-a/stop HTTP/1.1\r\nHost: x\r\n\r\n")
            await writer.drain()
            data = await asyncio.wait_for(reader.read(-1), 2)
            writer.close()
        finally:
            srv.close()
            await srv.wait_closed()
        assert b"502" in data.split(b"\r\n", 1)[0] and b"container check" in data
    asyncio.run(run())


@pytest.mark.skipif(not hasattr(asyncio, "start_unix_server"), reason="unix sockets only")
def test_mtls_proxy_end_to_end(tmp_path, data_dir, worker_state):
    async def run():
        sock = tmp_path / "d.sock"
        fake, seen = await _fake_docker(sock)
        worker.ensure_ca(worker_state)
        cert, key = worker.ensure_server_cert(worker_state, [])
        server_ctx = worker.make_server_ssl(cert, key, rw.server_ca_pem())
        proxy = worker.DockerProxy("unix://" + str(sock))
        srv = await asyncio.start_server(proxy.handle, "127.0.0.1", 0, ssl=server_ctx)
        port = srv.sockets[0].getsockname()[1]

        client = ssl.create_default_context(cafile=str(worker_state / "worker-ca.pem"))
        p = rw.ensure_client_identity()
        client.load_cert_chain(str(p["cert"]), str(p["key"]))

        ok = await _request(port, client, b"GET /v1.47/_ping HTTP/1.1\r\nHost: x\r\nConnection: keep-alive\r\n\r\n")
        assert b"200 OK" in ok and b'"conn_close": true' in ok
        denied = await _request(port, client, b"POST /v1.47/containers/phonos-model-a/exec HTTP/1.1\r\nHost: x\r\n\r\n")
        assert b"403" in denied.split(b"\r\n")[0]
        unlabelled = await _request(port, client, b"POST /v1.47/containers/other/stop HTTP/1.1\r\nHost: x\r\n\r\n")
        assert b"403" in unlabelled.split(b"\r\n")[0]
        labelled = await _request(port, client, b"POST /v1.47/containers/phonos-model-a/stop HTTP/1.1\r\nHost: x\r\n\r\n")
        assert b"200 OK" in labelled
        body = json.dumps(_create(Privileged=True)).encode()
        priv = await _request(port, client, b"POST /v1.47/containers/create?name=phonos-model-a HTTP/1.1\r\nHost: x\r\n"
                              b"Content-Type: application/json\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
        assert b"403" in priv.split(b"\r\n")[0] and b"Privileged" in priv
        body = json.dumps(_create(Binds=["phonos-model-a-cache:/cache"])).encode()
        good = await _request(port, client, b"POST /v1.47/containers/create?name=phonos-model-a HTTP/1.1\r\nHost: x\r\n"
                              b"Content-Type: application/json\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
        assert b"200 OK" in good

        # no client certificate, or one from another CA: the handshake fails
        anon = ssl.create_default_context(cafile=str(worker_state / "worker-ca.pem"))
        with pytest.raises((ssl.SSLError, ConnectionError, asyncio.IncompleteReadError, OSError)):
            data = await _request(port, anon, b"GET /_ping HTTP/1.1\r\nHost: x\r\n\r\n")
            if not data:
                raise ConnectionError("closed")
        other = tmp_path / "other"
        other.mkdir()
        worker.ensure_ca(other)
        ocert, okey = worker.ensure_server_cert(other, [])
        foreign = ssl.create_default_context(cafile=str(worker_state / "worker-ca.pem"))
        foreign.load_cert_chain(str(ocert), str(okey))
        with pytest.raises((ssl.SSLError, ConnectionError, asyncio.IncompleteReadError, OSError)):
            data = await _request(port, foreign, b"GET /_ping HTTP/1.1\r\nHost: x\r\n\r\n")
            if not data:
                raise ConnectionError("closed")

        assert not any("exec" in s or s.startswith("POST /v1.47/containers/other/stop") for s in seen)
        srv.close()
        fake.close()

    asyncio.run(run())


def test_server_cert_reissued_when_ips_change(worker_state):
    worker.ensure_ca(worker_state)
    c1, _ = worker.ensure_server_cert(worker_state, ["192.168.1.20"])
    first = c1.read_bytes()
    worker.ensure_server_cert(worker_state, ["192.168.1.20"])
    assert c1.read_bytes() == first  # unchanged IPs: kept
    worker.ensure_server_cert(worker_state, ["10.0.0.9"])
    assert c1.read_bytes() != first
    if os.name != "nt":
        assert (worker_state / "server.key").stat().st_mode & 0o077 == 0
