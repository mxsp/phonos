"""Cloud GPUs: Remote Workers that Phonos sets up over SSH (identity, scan, install plan, worker-API filter,
enrolment without a code, the setup job against a stand-in VM, the SSH link supervisor, routes).

    .venv/bin/python -m pytest tests/test_cloud_workers.py -q
"""
import re
import socket
import stat
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from phonos_app.helpers import cloud_workers as cw  # noqa: E402
from phonos_app.helpers import model_deploy as dep  # noqa: E402
from phonos_app.helpers import remote_links  # noqa: E402
from phonos_app.helpers import remote_workers as rw  # noqa: E402
from tests.test_container_manager import _client, flask_app  # noqa: E402,F401
from tests.test_remote_workers import app, data_dir, worker, worker_state  # noqa: E402,F401


@pytest.fixture(autouse=True)
def _clean_cloud(request):
    yield
    cw.shutdown()
    remote_links.shutdown()


@pytest.fixture()
def capp(app, data_dir):  # noqa: F811
    """Test app with no cloud records and internet workers allowed."""
    from phonos_app.helpers.database import get_db
    from phonos_app.helpers.lab_accounts import set_lab_setting

    def clear(allow):
        with app.app_context():
            db = get_db()
            set_lab_setting(db, cw.RECORDS_KEY, "{}")
            set_lab_setting(db, remote_links.ALLOW_KEY, "1" if allow else "0")
            db.commit()

    clear(True)
    yield app
    clear(False)


def _db(app):
    from phonos_app.helpers.database import get_db

    return get_db()


# --------------------------------------------------------------------------- identity and validation
def test_identity_is_created_once_and_private(data_dir):
    a = cw.identity_info()
    b = cw.identity_info()
    assert a["public_key"] == b["public_key"]
    assert re.match(r"^ssh-ed25519 AAAA[A-Za-z0-9+/=]+ phonos@\S+$", a["public_key"])
    assert a["fingerprint"].startswith("SHA256:") and a["username"] == "phonos"
    key = cw.key_paths()["key"]
    assert stat.S_IMODE(key.stat().st_mode) == 0o600
    assert "BEGIN OPENSSH PRIVATE KEY" in key.read_text()
    ci = a["cloud_init"]
    assert ci.startswith("#cloud-config\n") and "  - default\n" in ci and "- name: phonos" in ci
    assert a["public_key"] in ci and "NOPASSWD" in ci


@pytest.mark.parametrize("raw, ok", [
    ("203.0.113.10", True), ("2001:db8::1", True), ("[2001:db8::1]", True), ("gpu-1.example.org", True),
    ("", False), ("a b", False), ("1.2.3.4;rm -rf /", False), ("$(id)", False), ("-oProxyCommand=x", False),
    ("0.0.0.0", False), ("host_with_underscore", False), ("user@host", False),
])
def test_host_validation(raw, ok):
    if ok:
        assert cw.clean_host(raw)
    else:
        with pytest.raises(cw.CloudError):
            cw.clean_host(raw)


def test_user_port_name_validation():
    assert cw.clean_user("") == "phonos" and cw.clean_user("ubuntu") == "ubuntu"
    for bad in ("Root", "a;b", "-o", "x" * 40, "us er"):
        with pytest.raises(cw.CloudError):
            cw.clean_user(bad)
    assert cw.clean_port(None) == 22 and cw.clean_port("2222") == 2222
    for bad in ("0", "70000", "ssh"):
        with pytest.raises(cw.CloudError):
            cw.clean_port(bad)
    assert "'" not in cw.clean_name("it's mine", "1.2.3.4")
    assert cw.clean_name("", "1.2.3.4") == "Cloud GPU 1.2.3.4"


def test_ssh_argv_is_strict_and_keyed(data_dir):
    rec = {"id": "c-1", "host": "203.0.113.10", "port": 22, "user": "phonos"}
    argv = cw.ssh_argv(rec, "-N")
    joined = " ".join(argv)
    for must in ("BatchMode=yes", "StrictHostKeyChecking=yes", "IdentitiesOnly=yes", "PasswordAuthentication=no",
                 "HostKeyAlias=phonos-cloud-c-1", "GlobalKnownHostsFile=/dev/null", "-F /dev/null"):
        assert must in joined
    assert argv[-1] == "phonos@203.0.113.10" and argv[1:3] == ["-F", "/dev/null"]


# --------------------------------------------------------------------------- scan and install plan
NEBIUS_IMAGE = """os=Ubuntu 24.04.3 LTS
os_id=ubuntu
os_like=debian
arch=x86_64
user=phonos
sudo=yes
cpus=24
ram_kb=228589568
disk_free_kb=1300000000
nvidia_pci=0000:8a:00.0
gpu=NVIDIA RTX PRO 6000 Blackwell Server Edition, 97887, 580.95.05
driver=ok
docker=missing
docker_group=no
toolkit=missing
python=3.12.3
venv=no
curl=yes
apt=yes
worker=none
scan_done=1""".splitlines()


def test_parse_scan_and_needs_on_a_gpu_image():
    s = cw.parse_scan(NEBIUS_IMAGE)
    assert s["gpus"] == [{"name": "NVIDIA RTX PRO 6000 Blackwell Server Edition", "vram_gb": 95.6, "driver": "580.95.05"}]
    assert s["cpus"] == 24 and s["ram_gb"] == 218.0 and s["disk_free_gb"] > 1000
    assert s["needs"] == ["python", "docker", "docker_group", "toolkit"]


def test_needs_for_other_machines():
    ready = cw.parse_scan(["user=phonos", "docker=Docker version 27.5", "docker_group=yes", "docker_access=yes",
                           "docker_runtimes=io.containerd.runc.v2 nvidia runc", "driver=ok", "gpu=L40S, 46068, 570",
                           "python=3.12", "venv=yes", "curl=yes"])
    assert ready["needs"] == []
    cpu_only = cw.parse_scan(["user=root", "docker=missing", "python=3.12", "venv=yes", "curl=yes", "driver=missing"])
    assert cpu_only["needs"] == ["docker"]  # no NVIDIA hardware: no driver, no toolkit; root needs no group
    bare_gpu = cw.parse_scan(["user=ubuntu", "nvidia_pci=0000:00:05.0", "driver=missing", "docker=missing",
                              "python=missing", "curl=no"])
    assert bare_gpu["needs"] == ["driver", "python", "curl", "docker", "docker_group", "toolkit"]
    # toolkit installed but Docker not configured for it still counts as missing
    assert "toolkit" in cw.parse_scan(["driver=ok", "gpu=A100, 40000, 550", "docker_runtimes=runc",
                                       "toolkit=NVIDIA Container Toolkit CLI version 1.17"])["needs"]


def test_install_script_contains_only_what_is_needed():
    sc = cw.install_script(["docker", "toolkit"])
    assert "docker.io" in sc and "nvidia-container-toolkit" in sc and "nvidia-ctk runtime configure" in sc
    assert "ubuntu-drivers" not in sc and "python3-venv" not in sc
    assert "ClientAliveInterval" in sc and sc.rstrip().endswith('echo "install_done=1"')
    sc2 = cw.install_script(["toolkit", "docker_group", "docker"])  # always installed in a working order
    assert sc2.index("docker.io") < sc2.index("usermod") < sc2.index("nvidia-container-toolkit")


def test_worker_script_keeps_the_token_off_the_command_line():
    rec = {"api_port": 41234, "name": "Nebius 'RTX'"}
    sc = cw.worker_script(rec, "tok_ABC-123")
    assert "PHONOS_WORKER_ENROL_TOKEN='tok_ABC-123' sh" in sc
    assert "--server \"http://127.0.0.1:41234\"" in sc and "--no-lan" in sc
    assert "--name 'Nebius RTX'" in sc  # quotes removed: the name cannot break out of the shell string
    assert "/etc/systemd/system/phonos-worker.service" in sc and "enable --now phonos-worker.service" in sc
    assert "User=$(id -un)" in sc and "enable-linger" not in sc  # system service as the SSH user, no user systemd


# --------------------------------------------------------------------------- worker-API filter (Phonos side of -R)
@pytest.mark.parametrize("head, ok", [
    (b"GET /api/remote-workers/v1/hello HTTP/1.1\r\nHost: x", True),
    (b"POST /api/remote-workers/v1/pair HTTP/1.1\r\nHost: x\r\nContent-Length: 10", True),
    (b"GET /api/remote-workers/v1/setup.sh HTTP/1.1\r\nHost: x\r\nConnection: keep-alive", True),
    (b"GET /api/admin/models HTTP/1.1\r\nHost: x", False),
    (b"GET /login HTTP/1.1\r\nHost: x", False),
    (b"GET /api/remote-workers/v1/../../api/admin HTTP/1.1\r\nHost: x", False),
    (b"GET /api/remote-workers/v1/%2E%2E/admin HTTP/1.1\r\nHost: x", False),
    (b"PUT /api/remote-workers/v1/pair HTTP/1.1\r\nHost: x", False),
    (b"POST /api/remote-workers/v1/pair HTTP/1.1\r\nTransfer-Encoding: chunked", False),
    (b"POST /api/remote-workers/v1/pair HTTP/1.1\r\nContent-Length: 99999999", False),
    (b"garbage", False),
])
def test_filter_request(head, ok):
    new, _, reason = cw.filter_request(head)
    assert (new is not None) == ok, reason
    if ok:
        assert new.endswith(b"Connection: close\r\n\r\n") and b"keep-alive" not in new


class _Upstream(BaseHTTPRequestHandler):
    hits = []

    def do_GET(self):  # noqa: N802
        _Upstream.hits.append(self.path)
        body = b'{"service":"phonos-remote-workers"}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def _raw(port, data: bytes) -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
        s.sendall(data)
        s.shutdown(socket.SHUT_WR)
        out = b""
        while True:
            chunk = s.recv(65536)
            if not chunk:
                return out
            out += chunk


def test_api_filter_end_to_end(data_dir, monkeypatch):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("PHONOS_PORT_EFFECTIVE", str(srv.server_address[1]))
    monkeypatch.setenv("PHONOS_BIND_HOST_EFFECTIVE", "0.0.0.0")
    monkeypatch.delenv("PHONOS_HTTPS", raising=False)
    _Upstream.hits = []
    try:
        port = cw.api_filter_port()
        ok = _raw(port, b"GET /api/remote-workers/v1/hello HTTP/1.1\r\nHost: x\r\n\r\n")
        assert ok.startswith(b"HTTP/1.0 200") and b"phonos-remote-workers" in ok
        no = _raw(port, b"GET /api/admin/models HTTP/1.1\r\nHost: x\r\n\r\n")
        assert no.startswith(b"HTTP/1.1 403")
        # a second request smuggled behind an allowed one never reaches Phonos
        _raw(port, b"GET /api/remote-workers/v1/hello HTTP/1.1\r\nHost: x\r\n\r\n"
                   b"GET /api/admin/models HTTP/1.1\r\nHost: x\r\n\r\n")
        assert _Upstream.hits == ["/api/remote-workers/v1/hello", "/api/remote-workers/v1/hello"]
    finally:
        srv.shutdown()


# --------------------------------------------------------------------------- routes and enrolment
@pytest.mark.parametrize("method, url", [
    ("GET", "/api/admin/cloud-gpus"), ("POST", "/api/admin/cloud-gpus"), ("PATCH", "/api/admin/cloud-gpus/c-1"),
    ("POST", "/api/admin/cloud-gpus/c-1/setup"), ("POST", "/api/admin/cloud-gpus/c-1/reconnect"),
    ("GET", "/api/admin/cloud-gpus/c-1/log"), ("DELETE", "/api/admin/cloud-gpus/c-1"),
])
def test_routes_require_admin(capp, method, url):
    assert _client(capp, None).open(url, method=method, json={}).status_code == 401
    assert _client(capp, 2).open(url, method=method, json={}).status_code == 403


def test_list_shows_identity_and_no_secrets(capp):
    r = _client(capp, 1).get("/api/admin/cloud-gpus").get_json()
    assert r["identity"]["public_key"].startswith("ssh-ed25519 ") and r["items"] == [] and r["allow_internet"]
    assert "PRIVATE" not in str(r)


def _add(capp, monkeypatch, **body):
    started = []
    monkeypatch.setattr(cw, "start_setup", lambda app, db, cid, **kw: started.append(cid))
    payload = {"host": "203.0.113.10", "name": "Nebius RTX", "user": "phonos"}
    payload.update(body)
    r = _client(capp, 1).post("/api/admin/cloud-gpus", json=payload)
    return r, started


def test_add_validates_and_refuses_duplicates(capp, monkeypatch):
    r, started = _add(capp, monkeypatch)
    item = r.get_json()["item"]
    assert r.status_code == 200 and started == [item["id"]] and item["host"] == "203.0.113.10"
    assert "enrol_hash" not in item and "link_port" not in item
    r2, _ = _add(capp, monkeypatch)
    assert r2.status_code == 400 and "already added" in r2.get_json()["message"]
    r3, _ = _add(capp, monkeypatch, host="1.2.3.4;id")
    assert r3.status_code == 400


def test_setup_needs_the_internet_opt_in(capp):
    with capp.app_context():
        db = _db(capp)
        rec = cw.create_record(db, {"host": "203.0.113.11"})
        remote_links.set_allow_internet(db, False)
        with pytest.raises(cw.CloudError, match="internet"):
            cw.start_setup(capp, db, rec["id"])


def _enrol(capp, worker_state, token, remote="127.0.0.1"):  # noqa: F811
    anon = _client(capp, None)
    ca = worker.ensure_ca(worker_state)
    body = {"name": "x", "hostname": "vm", "os": "Linux", "port": 2377, "addresses": ["10.0.0.5"], "ca_pem": ca,
            "docker": {"available": True, "version": "27.5", "cpus": 24, "ram_gb": 218.0, "gpu_runtime": True},
            "link": "lan", "lan": False, "enrol_token": token}
    return anon.post("/api/remote-workers/v1/pair", json=body, environ_base={"REMOTE_ADDR": remote})


def test_enrol_token_pairs_without_a_code_once(capp, worker_state):  # noqa: F811
    anon, admin = _client(capp, None), _client(capp, 1)
    with capp.app_context():
        rec = cw.create_record(_db(capp), {"host": "203.0.113.12", "name": "Nebius RTX"})
        token = cw.issue_enrol_token(_db(capp), rec["id"])
    r = _enrol(capp, worker_state, token)
    assert r.status_code == 201 and r.get_json()["auto_approved"] is True
    p = r.get_json()
    st = anon.get(f"/api/remote-workers/v1/pair/{p['request_id']}", headers={"X-Pair-Secret": p["poll_secret"]}).get_json()
    assert st["state"] == "approved" and st["token"]
    with capp.app_context():
        db = _db(capp)
        t = dep.get_target(db, st["worker_id"])
        rec2 = cw.get_record(db, rec["id"])
        assert t["docker_host"] == f"tcp://127.0.0.1:{rec['link_port']}" and t["address"] == "203.0.113.12 (SSH)"
        assert t["name"] == "Nebius RTX" and rec2["target_id"] == t["id"] and rec2["enrol_hash"] == ""
        ws = rw.worker_status(db)[t["id"]]
        assert ws["link"] == "ssh" and ws["cloud_id"] == rec["id"]
    assert admin.get("/api/admin/remote-workers").get_json()["pending"] == []  # nothing for an admin to approve

    # the token works once
    assert _enrol(capp, worker_state, token).status_code == 400

    # heartbeats (arriving from the SSH link, i.e. loopback) keep the SSH address
    hb = anon.post("/api/remote-workers/v1/heartbeat", json={"addresses": ["10.0.0.9"], "port": 2377, "link": "lan"},
                   headers={"Authorization": "Bearer " + st["token"]}, environ_base={"REMOTE_ADDR": "127.0.0.1"})
    assert hb.status_code == 200 and hb.get_json()["link"] == "ssh"
    with capp.app_context():
        assert dep.get_target(_db(capp), st["worker_id"])["docker_host"] == f"tcp://127.0.0.1:{rec['link_port']}"
        remote_links.ensure(_db(capp))
        assert remote_links._WORKERS[st["worker_id"]]["link"] == "ssh"  # noqa: SLF001

    # removing the machine in the Model Library drops the cloud record as well
    assert admin.delete(f"/api/admin/model-targets/{st['worker_id']}").get_json()["status"] == "success"
    with capp.app_context():
        assert cw.get_record(_db(capp), rec["id"]) is None


def test_enrol_refused_when_expired_or_not_allowed(capp, worker_state):  # noqa: F811
    with capp.app_context():
        db = _db(capp)
        rec = cw.create_record(db, {"host": "203.0.113.13"})
        token = cw.issue_enrol_token(db, rec["id"])
        cw._update(db, rec["id"], enrol_expires=time.time() - 1)  # noqa: SLF001
    assert _enrol(capp, worker_state, token).status_code == 400
    with capp.app_context():
        db = _db(capp)
        token = cw.issue_enrol_token(db, rec["id"])
        remote_links.set_allow_internet(db, False)
    r = _enrol(capp, worker_state, token)
    assert r.status_code == 403 and "internet" in r.get_json()["message"]
    assert _enrol(capp, worker_state, "x" * 40).status_code == 400  # unknown token


def test_edit_changes_address_and_keeps_the_pinned_key(capp, monkeypatch):
    r, _ = _add(capp, monkeypatch, host="203.0.113.20")
    cid = r.get_json()["item"]["id"]
    with capp.app_context():
        cw._update(_db(capp), cid, host_keys=["ssh-ed25519 AAAAB"], fingerprint="ED25519 SHA256:x")  # noqa: SLF001
    admin = _client(capp, 1)
    assert admin.patch(f"/api/admin/cloud-gpus/{cid}", json={"host": "bad host"}).status_code == 400
    ok = admin.patch(f"/api/admin/cloud-gpus/{cid}", json={"host": "203.0.113.21"}).get_json()
    assert ok["item"]["host"] == "203.0.113.21"
    with capp.app_context():
        assert cw.get_record(_db(capp), cid)["host_keys"] == ["ssh-ed25519 AAAAB"]


# --------------------------------------------------------------------------- the setup job against a stand-in VM
class FakeVM:
    """Stands in for ssh/ssh-keyscan: answers the scan, records installs, enrols like the real worker would."""

    def __init__(self, capp, worker_state, host_key="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAINntkSL46xoS3lPn+BqesTkDv6G+28lwKuwxbIl+BIHt"):  # noqa: F811
        self.capp, self.worker_state, self.host_key = capp, worker_state, host_key
        self.installed = []
        self.scans = 0
        self.scripts = []

    def keyscan(self, host, port):
        return [self.host_key]

    def scan_lines(self):
        self.scans += 1
        if "docker" in self.installed:
            return [ln for ln in NEBIUS_IMAGE if not ln.startswith(("docker=", "docker_group=", "venv="))] + [
                "docker=Docker version 27.5.1", "docker_group=yes", "docker_access=yes", "venv=yes",
                "docker_runtimes=io.containerd.runc.v2 nvidia runc"]
        return list(NEBIUS_IMAGE)

    def capture(self, rec, script, timeout=120):
        self.scripts.append(script)
        if "signed_in=1" in script:
            return 0, ["signed_in=1"]
        if script is cw.SCAN_SCRIPT:
            return 0, self.scan_lines()
        if script is cw.UNINSTALL_SCRIPT:
            return 0, ["uninstall_done=1"]
        return 1, ["?"]

    def run(self, rec, script, on_line, timeout=1800):
        self.scripts.append(script)
        if "install_done=1" in script:
            self.installed += ["docker", "toolkit"]
            on_line("Installing Docker Engine")
            return 0
        m = re.search(r"PHONOS_WORKER_ENROL_TOKEN='([^']+)'", script)
        if m:
            self.token = m.group(1)
            r = _enrol(self.capp, self.worker_state, m.group(1))
            p = r.get_json()
            anon = _client(self.capp, None)
            tok = anon.get(f"/api/remote-workers/v1/pair/{p['request_id']}",
                           headers={"X-Pair-Secret": p["poll_secret"]}).get_json()["token"]
            anon.post("/api/remote-workers/v1/heartbeat", json={"port": 2377, "docker": {
                "available": True, "version": "27.5", "gpu_runtime": True}},
                headers={"Authorization": "Bearer " + tok}, environ_base={"REMOTE_ADDR": "127.0.0.1"})
            on_line("Enrolled by Phonos (set up over SSH)")
            return 0
        return 1


def _wait_state(capp, cid, done=("ready", "error"), timeout=30):
    deadline = time.time() + timeout
    while time.time() < deadline:
        with capp.app_context():
            rec = cw.get_record(_db(capp), cid)
        if rec and rec["state"] in done:
            return rec
        time.sleep(0.2)
    raise AssertionError(f"setup did not finish: {rec}")


def _fake(monkeypatch, vm):
    monkeypatch.setattr(cw, "tcp_open", lambda host, port, timeout=5: True)
    monkeypatch.setattr(cw, "keyscan", vm.keyscan)
    monkeypatch.setattr(cw, "capture_remote", vm.capture)
    monkeypatch.setattr(cw, "run_remote", vm.run)
    monkeypatch.setattr(cw, "sync", lambda db, allowed=None: None)
    monkeypatch.setattr(cw, "link_state", lambda cid: {"state": "up", "since": 0, "error": ""})


def test_setup_job_end_to_end(capp, worker_state, monkeypatch):  # noqa: F811
    vm = FakeVM(capp, worker_state)
    _fake(monkeypatch, vm)
    admin = _client(capp, 1)
    monkeypatch.setattr(cw, "start_setup", cw.start_setup)
    r = admin.post("/api/admin/cloud-gpus", json={"host": "203.0.113.30", "name": "Nebius RTX"}).get_json()
    assert r["started"] is True
    rec = _wait_state(capp, r["item"]["id"])
    assert rec["state"] == "ready", rec.get("error")
    assert rec["fingerprint"].startswith("ED25519 SHA256:") and rec["host_keys"] == [vm.host_key]
    assert vm.installed == ["docker", "toolkit"] and vm.scans == 2
    assert cw.known_hosts_text(rec["id"]) == f"phonos-cloud-{rec['id']} {vm.host_key}\n"
    log = admin.get(f"/api/admin/cloud-gpus/{rec['id']}/log").get_json()
    text = "\n".join(x["line"] for x in log["lines"])
    for must in ("Host key pinned", "Missing: Python 3 with venv, Docker Engine", "SSH link up", "Worker online"):
        assert must in text
    assert vm.token and vm.token not in text and "ENROL_TOKEN" not in text  # the token is never logged
    with capp.app_context():
        db = _db(capp)
        targets = [t for t in dep.list_targets(db) if t.get("kind") == "worker"]
    assert [t["name"] for t in targets] == ["Nebius RTX"]  # in the deploy picker

    # removing uninstalls on the VM and drops the target
    out = admin.delete(f"/api/admin/cloud-gpus/{rec['id']}").get_json()
    assert out["status"] == "success" and "uninstalled" in out["note"]
    with capp.app_context():
        assert not [t for t in dep.list_targets(_db(capp)) if t.get("kind") == "worker"]


def test_changed_host_key_stops_the_setup(capp, worker_state, monkeypatch):  # noqa: F811
    vm = FakeVM(capp, worker_state)
    _fake(monkeypatch, vm)
    with capp.app_context():
        rec = cw.create_record(_db(capp), {"host": "203.0.113.31"})
        cw._update(_db(capp), rec["id"], host_keys=["ssh-ed25519 AAAAOTHERKEY"], fingerprint="old")  # noqa: SLF001
        cw.start_setup(capp, _db(capp), rec["id"])
    done = _wait_state(capp, rec["id"])
    assert done["state"] == "error" and "host key changed" in done["error"]
    assert not vm.installed and vm.scans == 0
    with capp.app_context():
        cw.start_setup(capp, _db(capp), rec["id"], reset_host_key=True)
    assert _wait_state(capp, rec["id"])["state"] == "ready"


def test_missing_sudo_and_non_apt_are_explained(capp, worker_state, monkeypatch):  # noqa: F811
    vm = FakeVM(capp, worker_state)
    _fake(monkeypatch, vm)
    lines = [ln.replace("sudo=yes", "sudo=no") for ln in NEBIUS_IMAGE]
    monkeypatch.setattr(vm, "scan_lines", lambda: lines)
    with capp.app_context():
        rec = cw.create_record(_db(capp), {"host": "203.0.113.32", "user": "ubuntu"})
        cw.start_setup(capp, _db(capp), rec["id"])
    done = _wait_state(capp, rec["id"])
    assert done["state"] == "error" and "cannot use sudo" in done["error"] and "Docker Engine" in done["error"]


# --------------------------------------------------------------------------- link supervisor
def test_link_supervisor_states_and_single_holder(data_dir):
    ok = cw._Link("c-sup", [sys.executable, "-c", "import time; time.sleep(60)"])  # noqa: SLF001
    other = cw._Link("c-sup", [sys.executable, "-c", "import time; time.sleep(60)"])  # noqa: SLF001
    ok.start()
    try:
        deadline = time.time() + 10
        while time.time() < deadline and ok.state != "up":
            time.sleep(0.2)
        assert ok.state == "up"
        other.start()  # a second server process trying to keep the same link
        deadline = time.time() + 5
        while time.time() < deadline and other.state != "elsewhere":
            time.sleep(0.1)
        assert other.state == "elsewhere"  # one ssh per cloud GPU, even with several server processes
    finally:
        ok.stop()
        other.stop()
    ok.join(10)
    assert ok.state == "stopped"


def test_link_supervisor_reports_ssh_errors(data_dir):
    bad = cw._Link("c-bad", [sys.executable, "-c",  # noqa: SLF001
                             "import sys; sys.stderr.write('Permission denied (publickey).\\n'); sys.exit(255)"])
    bad.start()
    try:
        deadline = time.time() + 10
        while time.time() < deadline and bad.state != "down":
            time.sleep(0.1)
        assert bad.state == "down" and "Permission denied" in bad.last_error
    finally:
        bad.stop()


# --------------------------------------------------------------------------- worker side and labels
def test_worker_sends_the_enrol_token_and_skips_lan_rescans(worker_state, monkeypatch):  # noqa: F811
    sent = {}

    def fake_http(method, url, body=None, headers=None, timeout=10):
        if method == "POST":
            sent.update(body)
            return 201, {"request_id": "r1", "poll_secret": "s", "server_ca_pem": "CA", "server_id": "sid",
                         "expires_in": 600, "auto_approved": True}
        return 200, {"state": "approved", "token": "t", "worker_id": "w-1"}

    monkeypatch.setattr(worker, "http_json", fake_http)
    monkeypatch.setattr(worker, "docker_summary", lambda h: {"available": True})
    monkeypatch.setattr(worker.time, "sleep", lambda s: None)
    monkeypatch.setenv("PHONOS_WORKER_ENROL_TOKEN", "tok123")
    st = worker.State(worker_state)
    args = type("A", (), {"name": "vm", "port": 2377, "docker_host": "", "tunnel": "off", "no_lan": True})()
    assert worker._pair_attempt(st, {"url": "http://127.0.0.1:41000", "server_id": "sid"}, args, "WCA") is True
    assert sent["enrol_token"] == "tok123"

    called = []
    monkeypatch.setattr(worker, "discover", lambda: called.append(1) or [])
    hb = worker.Heartbeat(st, args, lambda ips: None, threading.Event())
    hb.failures = 9
    hb.rediscover()
    assert called == [] and hb.failures == 0


def test_data_location_label_for_ssh_forwarders():
    from phonos_app.helpers import model_location as ml

    remote_links._PORT_KIND[47555] = ("w-x", "ssh")  # noqa: SLF001
    try:
        assert ml._host_kind("http://127.0.0.1:47555/v1") == "ssh"  # noqa: SLF001
        loc = ml.resolve_custom_run_location("http://127.0.0.1:47555/v1")
        assert loc["label"] == "Cloud GPU (SSH link)" and loc["data_leaves"] is True
    finally:
        remote_links._PORT_KIND.pop(47555, None)  # noqa: SLF001


def test_customer_vms_never_get_the_dead_mans_switch():
    import inspect
    src = inspect.getsource(cw._setup_steps)  # noqa: SLF001
    assert 'rec.get("deadman")' in src  # only records the pool marked (pool VMs), never a customer's own VM


def test_worker_ca_works_with_long_cloud_host_names(tmp_path, monkeypatch):  # noqa: F811
    long_host = "computeinstance-e05wkqr45dwb784jgn-very-long-cloud-hostname-xyz"
    monkeypatch.setattr(worker.socket, "gethostname", lambda: long_host)
    assert len(worker.cert_cn("Phonos Local Remote Worker CA", long_host)) <= 64
    d = tmp_path / "w"
    d.mkdir()
    pem = worker.ensure_ca(d)  # raised "Attribute's length must be >= 1 and <= 64" before the fix
    assert "BEGIN CERTIFICATE" in pem
