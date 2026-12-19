"""Phonos Shell (helpers/shell_container.py, routes/api_shell.py, deploy/shell/phonos).

Docker is never contacted: a small fake Docker Engine API stands in for the socket.

    .venv/bin/python -m pytest tests/test_phonos_shell.py -q
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import socket
import sys
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)
os.environ.setdefault("ENCRYPTION_KEY", "a-secure-test-key-for-dev-use-32")

from phonos_app.helpers import container_manager as cm  # noqa: E402
from phonos_app.helpers import shell_container as sc  # noqa: E402

SHELL_DIR = Path(PROJECT_ROOT) / "deploy" / "shell"


class FakeDocker:
    kind = "unix"
    address = "/nonexistent.sock"

    def __init__(self):
        self.calls = []
        self.images = set()
        self.containers = {}  # name -> info
        self.volumes = set()
        self.builds = []

    def request(self, method, path, params=None, body=None, timeout=None):
        if path == "/version":
            return 200, json.dumps({"Version": "27", "ApiVersion": "1.46", "Os": "linux"}).encode()
        if path.startswith("/images/") and path.endswith("/json"):
            name = path[len("/images/"):-len("/json")]
            return (200, b"{}") if name in self.images else (404, b'{"message":"no such image"}')
        return 404, b'{"message":"not found"}'

    def json(self, method, path, params=None, body=None, timeout=None, ok=(200, 201, 204, 304)):
        self.calls.append((method, path, params, body))
        parts = path.strip("/").split("/")
        if path == "/version":
            return {"Version": "27", "ApiVersion": "1.46", "Os": "linux"}
        if path == "/containers/create":
            name = params["name"]
            cid = (name.replace("-", "") + "f" * 64)[:64]
            self.containers[name] = {"Id": cid, "Name": "/" + name, "Config": {"Labels": body["Labels"],
                                     "Image": body["Image"]}, "State": {"Status": "created", "Running": False},
                                     "HostConfig": body["HostConfig"], "body": body}
            for m in body["HostConfig"]["Mounts"]:
                self.volumes.add(m["Source"])
            return {"Id": cid}
        if parts[0] == "containers":
            c = self._find(parts[1])
            if c is None:
                raise cm.DockerError(404, "No such container")
            tail = parts[2] if len(parts) > 2 else ""
            if method == "DELETE":
                self.containers.pop(c["Name"][1:])
                return None
            if tail == "json":
                return c
            if tail in ("start", "restart"):
                c["State"] = {"Status": "running", "Running": True}
                return None
            if tail == "exec":
                return {"Id": "exec123"}
        if parts[0] == "volumes" and method == "DELETE":
            self.volumes.discard(parts[1])
            return None
        if parts[0] == "exec":
            return None
        raise AssertionError(f"unexpected call {method} {path}")

    def stream(self, method, path, params=None, data=None, content_type=None, timeout=None, on_line=None):
        self.builds.append(params["t"])
        self.images.add(params["t"])
        if on_line:
            on_line({"stream": "Step 1/5"})
        return 200

    def _find(self, ref):
        for name, c in self.containers.items():
            if ref in (name, c["Id"]) or c["Id"].startswith(ref):
                return c
        return None


@pytest.fixture
def docker(monkeypatch):
    fake = FakeDocker()
    cm.set_client(fake)
    monkeypatch.setattr(sc, "_secret", lambda: b"test-secret")
    sc._nonce_cache.clear()
    yield fake
    cm.set_client(None)
    sc._nonce_cache.clear()


# --------------------------------------------------------------------------- recipe
def test_recipe_files_exist_and_cli_is_stdlib_only():
    dockerfile = (SHELL_DIR / "Dockerfile").read_text()
    for name in ("phonos", "bashrc", "phonos-completion.bash"):
        assert f"COPY {name} " in dockerfile
        assert (SHELL_DIR / name).is_file()
    assert dockerfile.startswith("#") and "FROM alpine:" in dockerfile
    assert os.access(SHELL_DIR / "phonos", os.R_OK)
    src = (SHELL_DIR / "phonos").read_text()
    assert "import requests" not in src


def test_image_tag_follows_recipe_content():
    tag = sc.image_ref()
    assert tag.startswith("phonos/shell:") and len(tag.split(":")[1]) == 12
    assert sc.image_ref() == tag


# --------------------------------------------------------------------------- tokens + lifecycle
def test_ensure_builds_creates_and_starts(docker):
    said = []
    cid = sc.ensure(7, "ada", "http://127.0.0.1:5000", progress=said.append)
    c = docker.containers["phonos-shell-u7"]
    assert c["Id"] == cid and c["State"]["Running"]
    assert docker.builds == [sc.image_ref()]
    hc = c["body"]["HostConfig"]
    assert hc["NetworkMode"] == sc.network_mode()
    assert hc["Memory"] == sc.MEMORY and hc["PidsLimit"] == sc.PIDS and hc["NanoCpus"] == sc.NANO_CPUS
    assert hc["Mounts"][0]["Source"] == "phonos-shell-u7-home"
    env = dict(e.split("=", 1) for e in c["body"]["Env"])
    assert env["PHONOS_URL"] == "http://127.0.0.1:5000"
    assert sc.verify_token(env["PHONOS_SHELL_TOKEN"]) == 7
    assert any("Building" in s for s in said)

    # Second open reuses the container and does not rebuild.
    assert sc.ensure(7, "ada", "http://127.0.0.1:5000") == cid
    assert docker.builds == [sc.image_ref()]


def test_token_rejects_tampering_and_dies_with_reset(docker):
    sc.ensure(3, "bob", "http://127.0.0.1:5000")
    token = dict(e.split("=", 1) for e in docker.containers["phonos-shell-u3"]["body"]["Env"])["PHONOS_SHELL_TOKEN"]
    assert sc.verify_token(token) == 3
    _, uid, nonce, sig = token.split(".")
    assert sc.verify_token(f"ps1.4.{nonce}.{sig}") is None          # other user
    assert sc.verify_token(f"ps1.{uid}.{nonce}.{'0' * len(sig)}") is None
    assert sc.verify_token("garbage") is None and sc.verify_token("") is None

    out = sc.reset(3)
    assert out["removed"] and "phonos-shell-u3" not in docker.containers
    assert "phonos-shell-u3-home" not in docker.volumes
    assert sc.verify_token(token) is None  # old container's token is revoked

    sc.ensure(3, "bob", "http://127.0.0.1:5000")
    new = dict(e.split("=", 1) for e in docker.containers["phonos-shell-u3"]["body"]["Env"])["PHONOS_SHELL_TOKEN"]
    assert new != token and sc.verify_token(new) == 3 and sc.verify_token(token) is None


def test_status_and_restart(docker):
    assert sc.status(5)["state"] == "missing"
    assert sc.restart(5) == {"restarted": False}
    sc.ensure(5, "eve", "http://127.0.0.1:5000")
    st = sc.status(5)
    assert st["state"] == "running" and st["image_present"] and not st["outdated"]
    assert sc.restart(5) == {"restarted": True}


def test_exec_create_passes_fresh_token_and_size(docker):
    cid = sc.ensure(9, "kim", "http://127.0.0.1:8443")
    assert sc.exec_create(cid, 9, "kim", "https://127.0.0.1:8443", 100, 30) == "exec123"
    body = [c for c in docker.calls if c[1].endswith("/exec")][-1][3]
    env = dict(e.split("=", 1) for e in body["Env"])
    assert body["Tty"] and body["ConsoleSize"] == [30, 100]
    assert env["PHONOS_URL"] == "https://127.0.0.1:8443" and sc.verify_token(env["PHONOS_SHELL_TOKEN"]) == 9


def test_exec_attach_handles_hijack_and_errors():
    a, b = socket.socketpair()

    def daemon():
        req = b""
        while b"\r\n\r\n" not in req:
            req += b.recv(4096)
        assert req.startswith(b"POST /exec/abc/start HTTP/1.1") and b"Upgrade: tcp" in req
        b.sendall(b"HTTP/1.1 101 UPGRADED\r\nConnection: Upgrade\r\nUpgrade: tcp\r\n\r\nhello$ ")

    t = threading.Thread(target=daemon)
    t.start()
    s, rest = sc.exec_attach("abc", sock_factory=lambda: a)
    t.join()
    assert rest == b"hello$ "
    s.close()
    b.close()

    a, b = socket.socketpair()
    b.sendall(b"HTTP/1.1 404 Not Found\r\nContent-Length: 2\r\n\r\n{}")
    with pytest.raises(cm.DockerError):
        sc.exec_attach("abc", sock_factory=lambda: a)
    b.close()


def test_phonos_url(monkeypatch):
    monkeypatch.delenv("PHONOS_SHELL_URL", raising=False)
    assert sc.phonos_url({"wsgi.url_scheme": "http", "SERVER_PORT": "5000"}) == "http://127.0.0.1:5000"
    proxied = {"wsgi.url_scheme": "https", "SERVER_PORT": "443",
               "werkzeug.proxy_fix.orig": {"wsgi.url_scheme": "http", "SERVER_PORT": "8000"}}
    assert sc.phonos_url(proxied) == "http://127.0.0.1:8000"
    monkeypatch.setenv("PHONOS_SHELL_URL", "http://10.0.0.2:9000/")
    assert sc.phonos_url({}) == "http://10.0.0.2:9000"


# --------------------------------------------------------------------------- routes
@pytest.fixture(scope="module")
def flask_app():
    patches = [patch("production.config.Config.DEV_MODE", False), patch("redis.ConnectionPool"),
               patch("production.database.validate_database_config", return_value=True)]
    for p in patches:
        p.start()
    try:
        from production.main import app
        import phonos_app.routes  # noqa: F401
        from production.database import init_db
        from phonos_app.helpers.database import get_db
    except Exception as exc:  # pragma: no cover
        for p in patches:
            p.stop()
        pytest.skip(f"app cannot be imported here: {exc}")
    fd, path = tempfile.mkstemp(suffix=".db")
    saved = {k: app.config.get(k) for k in ("DATABASE_FILE", "DATABASE_URL", "TESTING")}
    app.config.update(DATABASE_FILE=path, TESTING=True)
    with app.app_context():
        init_db()
        db = get_db()
        db.execute("INSERT INTO users (id, user_id, username, credits, is_admin) VALUES (1,'u-admin','admin',0,1)")
        db.execute("INSERT INTO users (id, user_id, username, credits, is_admin) VALUES (2,'u-user','user',0,0)")
        db.commit()
    yield app
    app.config.update(saved)
    os.close(fd)
    os.unlink(path)
    for p in patches:
        p.stop()


def _client(app, uid):
    c = app.test_client()
    if uid:
        with c.session_transaction() as s:
            s["user_id"] = uid
            s["username"] = "admin" if uid == 1 else "user"
    return c


@pytest.mark.parametrize("method, url", [("GET", "/api/shell/status"), ("POST", "/api/shell/restart"),
                                         ("POST", "/api/shell/reset")])
def test_shell_admin_routes_require_admin(flask_app, docker, method, url):
    assert _client(flask_app, None).open(url, method=method, json={}).status_code == 401
    assert _client(flask_app, 2).open(url, method=method, json={}).status_code == 403
    assert _client(flask_app, 1).open(url, method=method, json={}).status_code == 200


def test_reset_route_removes_container(flask_app, docker):
    with flask_app.app_context():
        sc.ensure(1, "admin", "http://127.0.0.1:5000")
    r = _client(flask_app, 1).post("/api/shell/reset", json={})
    assert r.get_json()["removed"] is True and "phonos-shell-u1" not in docker.containers


def test_cli_token_authenticates_as_owner_without_cookie(flask_app, docker):
    with flask_app.app_context():
        sc.ensure(2, "user", "http://127.0.0.1:5000")
    token = dict(e.split("=", 1) for e in docker.containers["phonos-shell-u2"]["body"]["Env"])["PHONOS_SHELL_TOKEN"]
    c = flask_app.test_client()
    r = c.get("/api/shell/whoami", headers={sc.HEADER: token})
    assert r.status_code == 200
    data = r.get_json()
    assert data["user_id"] == 2 and data["username"] == "user" and data["is_admin"] is False and data["via_shell"]
    assert "Set-Cookie" not in r.headers
    # The token carries that user's permissions only.
    assert c.get("/api/shell/status", headers={sc.HEADER: token}).status_code == 403
    assert c.get("/api/shell/whoami", headers={sc.HEADER: token[:-2] + "00"}).status_code == 401
    assert c.get("/api/shell/whoami").status_code == 401  # no token, no cookie carried over


def test_route_catalog_lists_every_function(flask_app, docker):
    routes = _client(flask_app, 1).get("/api/shell/routes").get_json()["routes"]
    by_path = {(r["path"], m) for r in routes for m in r["methods"]}
    assert ("/api/jobs", "GET") in by_path and ("/api/projects", "POST") in by_path
    assert ("/api/shell/reset", "POST") in by_path
    assert not any(r["path"].startswith("/static") for r in routes)
    assert len(routes) > 200


# --------------------------------------------------------------------------- CLI
@pytest.fixture
def cli(monkeypatch, tmp_path):
    loader = importlib.machinery.SourceFileLoader("phonos_shell_cli", str(SHELL_DIR / "phonos"))
    spec = importlib.util.spec_from_loader("phonos_shell_cli", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    monkeypatch.setattr(mod, "CACHE", str(tmp_path / "routes.json"))
    monkeypatch.setenv("PHONOS_URL", "http://127.0.0.1:5000")
    monkeypatch.setenv("PHONOS_SHELL_TOKEN", "tok")
    return mod


def test_cli_fields_and_path_filling(cli):
    opts = cli.parse_fields(["name=My project", "n:=3", "tags:=[\"a\"]", "--raw"])
    assert opts["fields"] == {"name": "My project", "n": 3, "tags": ["a"]} and opts["raw"]
    fields = {"job_id": "a/b", "x": "1"}
    assert cli.fill_path("/api/jobs/<string:job_id>/logs", fields) == "/api/jobs/a%2Fb/logs"
    assert fields == {"x": "1"}
    with pytest.raises(cli.CliError):
        cli.fill_path("/api/jobs/<job_id>", {})
    with pytest.raises(cli.CliError):
        cli.parse_fields(["loose"])


def test_cli_call_by_name(cli, monkeypatch, capsys):
    sent = []
    catalog = [{"endpoint": "api_jobs_logs", "path": "/api/jobs/<string:job_id>/logs", "methods": ["GET"]},
               {"endpoint": "projects", "path": "/api/projects", "methods": ["GET", "POST"]}]

    def fake_request(method, path, query=None, body=None, files=None, timeout=300):
        sent.append((method, path, query, body))
        if path == "/api/shell/routes":
            return 200, "application/json", json.dumps({"routes": catalog}).encode()
        return 200, "application/json", b'{"ok": true}'

    monkeypatch.setattr(cli, "request", fake_request)
    assert cli.main(["call", "api_jobs_logs", "job_id=j1", "tail=5"]) == 0
    assert sent[-1] == ("GET", "/api/jobs/j1/logs", {"tail": "5"}, None)
    assert cli.main(["call", "projects", "name=P"]) == 0
    assert sent[-1] == ("POST", "/api/projects", None, {"name": "P"})
    assert cli.main(["post", "/api/x", "-d", '{"a": 1}', "b=2"]) == 0
    assert sent[-1] == ("POST", "/api/x", None, {"a": 1, "b": "2"})
    assert '"ok": true' in capsys.readouterr().out
    with pytest.raises(cli.CliError, match="Did you mean"):
        cli.main(["call", "proj"])



# --------------------------------------------------------------------------- network (security review 2026-12-19)
def test_bridge_network_when_phonos_listens_everywhere(monkeypatch):
    monkeypatch.delenv("PHONOS_SHELL_NETWORK", raising=False)
    monkeypatch.setenv("PHONOS_BIND_HOST_EFFECTIVE", "0.0.0.0")
    monkeypatch.setenv("PHONOS_PORT_EFFECTIVE", "5041")
    body = sc.create_body(7, "ada", "img", "n", "http://host.docker.internal:5041")
    assert body["HostConfig"]["NetworkMode"] == "bridge"
    assert body["HostConfig"]["ExtraHosts"] == ["host.docker.internal:host-gateway"]
    assert sc.phonos_url({"SERVER_PORT": "5041", "wsgi.url_scheme": "http"}) == "http://host.docker.internal:5041"
    assert sc.own_url().endswith("://host.docker.internal:5041")


def test_host_network_only_for_a_loopback_bound_phonos(monkeypatch):
    monkeypatch.delenv("PHONOS_SHELL_NETWORK", raising=False)
    monkeypatch.setenv("PHONOS_BIND_HOST_EFFECTIVE", "127.0.0.1")
    body = sc.create_body(7, "ada", "img", "n", "http://127.0.0.1:5000")
    assert body["HostConfig"]["NetworkMode"] == "host" and "ExtraHosts" not in body["HostConfig"]
    assert sc.phonos_url({"SERVER_PORT": "5000"}) == "http://127.0.0.1:5000"
    monkeypatch.setenv("PHONOS_SHELL_NETWORK", "bridge")
    assert sc.network_mode() == "bridge"


def test_old_host_network_container_is_recreated(docker, monkeypatch):
    monkeypatch.delenv("PHONOS_SHELL_NETWORK", raising=False)
    monkeypatch.setenv("PHONOS_BIND_HOST_EFFECTIVE", "127.0.0.1")
    sc.ensure(9, "bo", "http://127.0.0.1:5000")
    assert not any(m == "DELETE" for m, *_ in docker.calls)
    monkeypatch.setenv("PHONOS_BIND_HOST_EFFECTIVE", "0.0.0.0")
    sc.ensure(9, "bo", "http://host.docker.internal:5000")
    assert any(m == "DELETE" and p.startswith("/containers/") for m, p, *_ in docker.calls)
    assert "phonos-shell-u9-home" in docker.volumes  # the home volume stays
    assert docker.containers["phonos-shell-u9"]["body"]["HostConfig"]["NetworkMode"] == "bridge"
