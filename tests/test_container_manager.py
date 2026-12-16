"""Server Settings → Containers (phonos_app/helpers/container_manager.py + routes/api_containers.py).

Docker is never contacted: a fake Docker Engine API stands in for the socket.

    .venv/bin/python -m pytest tests/test_container_manager.py -q
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
from unittest.mock import MagicMock, patch

import pytest

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)
os.environ.setdefault("ENCRYPTION_KEY", "a-secure-test-key-for-dev-use-32")

from phonos_app.helpers import container_manager as cm  # noqa: E402
from pathlib import Path  # noqa: E402

MODELS_DIR = Path(PROJECT_ROOT) / "deploy" / "models"
DBS_DIR = Path(PROJECT_ROOT) / "deploy" / "databases"


# --------------------------------------------------------------------------- fake Docker
def _frame(stream: int, text: str) -> bytes:
    data = text.encode()
    return bytes([stream, 0, 0, 0]) + len(data).to_bytes(4, "big") + data


class FakeDocker:
    """In-memory stand-in for the Docker Engine API (only what container_manager calls)."""

    kind = "unix"

    def __init__(self):
        self.calls = []
        self.builds = []
        self.fail_build = None
        self.images = {"postgres:16-alpine"}
        self.volumes = {}
        self.containers = {}
        self.fail_start = None
        self.pull_error = None
        self.add("aaaaaaaaaaaa1111", "phonos-db-main", {"phonos.managed": "true", "phonos.kind": "database",
                                                         "phonos.template": "postgres-16"},
                 state="running", status="Up 2 hours (healthy)",
                 ports=[{"PrivatePort": 5432, "PublicPort": 5433, "IP": "127.0.0.1", "Type": "tcp"},
                        {"PrivatePort": 5432, "PublicPort": 5433, "IP": "::1", "Type": "tcp"}])
        self.add("bbbbbbbbbbbb2222", "phonos-model-esmfold", {"phonos.model": "esmfold"},
                 state="exited", status="Exited (0) 3 minutes ago")
        self.add("cccccccccccc3333", "someone-elses-app", {"com.example": "x"}, state="running", status="Up",
                 ports=[{"PrivatePort": 80, "PublicPort": 8080, "IP": "0.0.0.0", "Type": "tcp"}])

    def add(self, cid, name, labels, state="running", status="Up", ports=None, tty=False, mounts=None):
        self.containers[cid] = {"Id": cid, "Names": ["/" + name], "Labels": labels, "State": state,
                                "Status": status, "Ports": ports or [], "Image": "img", "Created": 1,
                                "Tty": tty, "Mounts": mounts or [], "body": None}

    def _find(self, ref):
        for c in self.containers.values():
            if c["Id"].startswith(ref) or c["Names"][0] == "/" + ref:
                return c
        return None

    def request(self, method, path, params=None, body=None, timeout=None):
        self.calls.append((method, path, params, body))
        parts = path.strip("/").split("/")
        if path == "/version":
            return 200, json.dumps({"Version": "27.1.0", "ApiVersion": "1.46", "Os": "linux"}).encode()
        if path == "/containers/json":
            flt = json.loads((params or {}).get("filters", "{}")).get("label", [])
            out = []
            for c in self.containers.values():
                ok = True
                for f in flt:
                    k, _, v = f.partition("=")
                    ok = ok and (k in c["Labels"]) and (not v or c["Labels"][k] == v)
                if ok:
                    out.append({k: c[k] for k in ("Id", "Names", "Labels", "State", "Status", "Ports", "Image", "Created")})
            return 200, json.dumps(out).encode()
        if parts[0] == "images" and parts[-1] == "json":
            name = "/".join(parts[1:-1])
            return (200, b"{}") if name in self.images else (404, b'{"message":"No such image"}')
        if path == "/images/create":
            if self.pull_error:
                return 200, json.dumps({"error": self.pull_error}).encode() + b"\n"
            self.images.add(f"{params['fromImage']}:{params['tag']}")
            return 200, b'{"status":"Pulling"}\n{"status":"Done"}\n'
        if path == "/volumes/create":
            self.volumes.setdefault(body["Name"], body.get("Labels") or {})
            return 201, json.dumps({"Name": body["Name"]}).encode()
        if parts[0] == "volumes":
            name = parts[1]
            if method == "DELETE":
                self.volumes.pop(name, None)
                return 204, b""
            if name not in self.volumes:
                return 404, b'{"message":"no such volume"}'
            return 200, json.dumps({"Name": name, "Labels": self.volumes[name]}).encode()
        if path == "/containers/create":
            name = params["name"]
            if self._find(name):
                return 409, b'{"message":"Conflict. The container name is already in use"}'
            cid = (name.replace("-", "") + "0" * 16)[:16]
            if self._find(cid):
                cid = cid[:-4] + format(len(self.containers), "04d")
            mounts = [{"Type": m["Type"], "Name": m["Source"] if m["Type"] == "volume" else None,
                       "Source": m["Source"], "Destination": m["Target"], "RW": not m.get("ReadOnly")}
                      for m in body["HostConfig"]["Mounts"]]
            ports = [{"PrivatePort": int(k.split("/")[0]), "PublicPort": int(v[0]["HostPort"]), "IP": v[0]["HostIp"],
                      "Type": "tcp"} for k, v in body["HostConfig"]["PortBindings"].items()]
            self.add(cid, name, body["Labels"], state="created", status="Created", mounts=mounts, ports=ports)
            self.containers[cid]["body"] = body
            return 201, json.dumps({"Id": cid}).encode()
        if parts[0] == "containers":
            c = self._find(parts[1])
            if not c:
                return 404, b'{"message":"No such container"}'
            tail = parts[2] if len(parts) > 2 else ""
            if method == "DELETE":
                self.containers.pop(c["Id"])
                return 204, b""
            if tail == "json":
                b = c["body"] or {}
                hc = b.get("HostConfig") or {"Memory": 1073741824, "NanoCpus": 1000000000}
                net = {f"{p['PrivatePort']}/tcp": [{"HostIp": p["IP"], "HostPort": str(p["PublicPort"])}] for p in c["Ports"]}
                return 200, json.dumps({
                    "Id": c["Id"], "Name": c["Names"][0], "RestartCount": 0, "Mounts": c["Mounts"],
                    "Config": {"Labels": c["Labels"], "Image": c["Image"], "Tty": c["Tty"], "Env": b.get("Env") or []},
                    "State": {"Status": c["State"], "ExitCode": 0,
                              "Health": {"Status": "healthy", "FailingStreak": 0,
                                         "Log": [{"ExitCode": 0, "Output": "accepting connections"}]}},
                    "HostConfig": hc, "NetworkSettings": {"Ports": net},
                }).encode()
            if tail == "rename":
                c["Names"] = ["/" + params["name"]]
                return 204, b""
            if tail == "update":
                c["update"] = body
                return 200, b'{"Warnings":[]}'

            if tail == "start":
                if self.fail_start:
                    return 500, json.dumps({"message": self.fail_start}).encode()
                if c["State"] == "running":
                    return 304, b""
                c["State"] = "running"
                return 204, b""
            if tail == "stop":
                c["State"] = "exited"
                return 204, b""
            if tail == "restart":
                c["State"] = "running"
                return 204, b""
            if tail == "logs":
                if c["Tty"]:
                    return 200, b"tty line 1\ntty line 2\n"
                return 200, _frame(1, "ready to accept connections\n") + _frame(2, "warning: x\n")
            if tail == "stats":
                return 200, json.dumps({
                    "cpu_stats": {"cpu_usage": {"total_usage": 2_000_000}, "system_cpu_usage": 20_000_000, "online_cpus": 4},
                    "precpu_stats": {"cpu_usage": {"total_usage": 1_000_000}, "system_cpu_usage": 10_000_000},
                    "memory_stats": {"usage": 300 * 2**20, "limit": 1024 * 2**20, "stats": {"inactive_file": 44 * 2**20}},
                }).encode()
        return 404, b'{"message":"unhandled in fake"}'

    def stream(self, method, path, params=None, data=None, content_type="application/json", timeout=None, on_line=None):
        self.calls.append((method, path, params, None))
        if path == "/images/create":
            if self.pull_error:
                cm._stream_line(json.dumps({"error": self.pull_error}).encode(), on_line)
            self.images.add(f"{params['fromImage']}:{params['tag']}")
            cm._stream_line(b'{"status":"Pulling"}', on_line)
            return 200
        if path == "/build":
            import io
            import tarfile
            names = tarfile.open(fileobj=io.BytesIO(data)).getnames()
            self.builds.append({"params": params, "files": names, "content_type": content_type})
            if self.fail_build:
                cm._stream_line(json.dumps({"error": self.fail_build}).encode(), on_line)
            cm._stream_line(b'{"stream":"Step 1/9 : FROM base"}', on_line)
            self.images.add(params["t"])
            return 200
        raise AssertionError(path)

    def json(self, method, path, params=None, body=None, timeout=None, ok=(200, 201, 204, 304)):
        return cm.DockerAPI.json(self, method, path, params, body, timeout, ok)


@pytest.fixture
def docker():
    fake = FakeDocker()
    cm.set_client(fake)
    cm._JOBS.clear()
    yield fake
    cm.set_client(None)
    cm._JOBS.clear()


# --------------------------------------------------------------------------- unavailable
def test_status_without_socket_is_a_clean_unavailable_state(tmp_path):
    cm.set_client(cm.DockerAPI(("unix", str(tmp_path / "missing.sock"))))
    try:
        st = cm.status()
        assert st["available"] is False
        assert "not installed or not running" in st["detail"]
        with pytest.raises(cm.DockerUnavailable):
            cm.list_containers()
    finally:
        cm.set_client(None)


def test_permission_denied_socket_explains_docker_group(tmp_path):
    sock = tmp_path / "docker.sock"
    sock.write_text("")
    api = cm.DockerAPI(("unix", str(sock)))
    with patch.object(cm._UnixHTTPConnection, "connect", side_effect=PermissionError("denied")):
        with pytest.raises(cm.DockerUnavailable, match="docker' group"):
            api.request("GET", "/version")


def test_docker_host_env_selects_endpoint(monkeypatch):
    monkeypatch.setenv("DOCKER_HOST", "tcp://10.0.0.5:2375")
    assert cm._docker_endpoint() == ("tcp", "10.0.0.5:2375")
    monkeypatch.setenv("DOCKER_HOST", "unix:///run/user/1000/docker.sock")
    assert cm._docker_endpoint() == ("unix", "/run/user/1000/docker.sock")
    monkeypatch.delenv("DOCKER_HOST")
    assert cm._docker_endpoint() == ("unix", "/var/run/docker.sock")


# --------------------------------------------------------------------------- listing
def test_list_groups_containers_by_kind_and_computes_stats(docker):
    out = cm.list_containers(with_stats=True)
    names = {k: [c["name"] for c in v] for k, v in out["containers"].items()}
    assert names == {"database": ["phonos-db-main"], "refdb": [], "notebook": [], "model": ["phonos-model-esmfold"],
                     "other": ["someone-elses-app"]}
    assert out["containers"]["other"][0]["managed_by"] == "other"
    db = out["containers"]["database"][0]
    assert db["health"] == "healthy"
    assert db["ports"] == [{"container": 5432, "host": 5433, "ip": "127.0.0.1", "proto": "tcp"}]  # IPv6 dup merged
    assert db["expose_lan"] is False
    assert db["cpu_percent"] == 40.0  # 1e6 / 1e7 * 4 cpus * 100
    assert db["mem_bytes"] == 256 * 2**20 and db["mem_percent"] == 25.0
    model = out["containers"]["model"][0]
    assert model["managed_by"] == "model_library" and "cpu_percent" not in model  # stopped: no stats call


def test_notebook_kernel_containers_are_listed_under_notebook(docker):
    docker.add(
        "dddddddddddd4444",
        "phonos-nb-abc123def456",
        {
            "phonos.notebook.session": "abc123def4567890",
            "phonos.notebook.user": "2",
            "phonos.notebook.id": "7",
            "phonos.notebook.project": "3",
            "phonos.notebook.runtime_level": "quantum",
        },
        state="running",
        status="Up 10 minutes",
    )
    docker.containers["dddddddddddd4444"]["Image"] = "phonos/notebook-kernel:latest"
    docker.add(
        "eeeeeeeeeeee5555",
        "legacy-nb-worker",
        {},
        state="exited",
        status="Exited (0) 2 minutes ago",
    )
    docker.containers["eeeeeeeeeeee5555"]["Image"] = "phonos/notebook-kernel:latest"
    docker.add(
        "ffffffffffff6666",
        "phonos-wolfram-svc",
        {},
        state="running",
        status="Up 1 hour",
    )
    docker.containers["ffffffffffff6666"]["Image"] = "phonos/wolfram-svc:latest"

    out = cm.list_containers(with_stats=True)
    nb_rows = {c["name"]: c for c in out["containers"]["notebook"]}
    assert set(nb_rows.keys()) == {"phonos-nb-abc123def456", "legacy-nb-worker", "phonos-wolfram-svc"}
    assert "phonos-nb-abc123def456" not in [c["name"] for c in out["containers"]["other"]]

    nb = nb_rows["phonos-nb-abc123def456"]
    assert nb["kind"] == "notebook"
    assert nb["managed_by"] == "notebook_kernel"
    assert nb["template"] == "notebook-kernel"
    assert nb["notebook_id"] == "7"
    assert nb["notebook_session"] == "abc123def4567890"
    assert nb["notebook_user"] == "2"
    assert nb["notebook_project"] == "3"
    assert nb["notebook_runtime"] == "quantum"
    assert nb["cpu_percent"] == 40.0

    insp = cm.inspect("phonos-nb-abc123def456")
    assert insp["kind"] == "notebook"
    assert insp["managed_by"] == "notebook_kernel"
    assert insp["notebook_id"] == "7"
    assert cm.action("phonos-nb-abc123def456", "stop")["action"] == "stop"


# --------------------------------------------------------------------------- guard
def test_other_containers_can_be_stopped_and_read_but_not_reconfigured(docker):
    assert cm.action("cccccccccccc", "stop")["action"] == "stop"
    assert docker.containers["cccccccccccc3333"]["State"] == "exited"
    assert cm.inspect("someone-elses-app")["managed_by"] == "other"
    assert "logs" in cm.logs("someone-elses-app")
    with pytest.raises(cm.ContainerNotManaged):
        cm.current_config("someone-elses-app")
    with pytest.raises(cm.ContainerNotManaged):
        cm.data_status("someone-elses-app")


@pytest.mark.parametrize("ref", ["../etc", "a b", "", "x" * 200, "id;rm"])
def test_invalid_refs_rejected(docker, ref):
    with pytest.raises(ValueError):
        cm.inspect(ref)


def test_logs_and_inspect_unknown_container(docker):
    with pytest.raises(cm.ContainerNotManaged):
        cm.logs("nope")
    with pytest.raises(cm.ContainerNotManaged):
        cm.inspect("nope")


def test_start_stop_restart_managed(docker):
    assert cm.action("phonos-db-main", "stop")["action"] == "stop"
    assert docker.containers["aaaaaaaaaaaa1111"]["State"] == "exited"
    cm.action("aaaaaaaaaaaa", "start")
    cm.action("aaaaaaaaaaaa", "start")  # 304 already running is fine
    cm.action("bbbbbbbbbbbb", "restart")  # Model Library containers may be restarted here
    with pytest.raises(ValueError):
        cm.action("aaaaaaaaaaaa", "kill")


def test_model_library_and_other_containers_can_be_removed(docker):
    out = cm.remove("phonos-model-esmfold", delete_data=True)
    assert out["managed_by"] == "model_library" and out["model_id"] == "esmfold" and out["removed_volumes"] == []
    assert "bbbbbbbbbbbb2222" not in docker.containers
    out = cm.remove("someone-elses-app", delete_data=True)
    assert out["managed_by"] == "other" and out["removed_volumes"] == []  # named volumes of others are never deleted
    assert "cccccccccccc3333" not in docker.containers


def test_logs_demux_and_tail_clamped(docker):
    out = cm.logs("aaaaaaaaaaaa", tail=999999)
    assert out["tail"] == cm.LOG_TAIL_MAX
    assert out["logs"] == "ready to accept connections\nwarning: x\n"
    params = [c for c in docker.calls if c[1].endswith("/logs")][-1][2]
    assert params["tail"] == str(cm.LOG_TAIL_MAX)
    docker.containers["aaaaaaaaaaaa1111"]["Tty"] = True
    assert cm.logs("aaaaaaaaaaaa", tail=1)["logs"].startswith("tty line 1")


def test_inspect_reports_health(docker):
    info = cm.inspect("phonos-db-main")
    assert info["health"]["status"] == "healthy"
    assert info["memory_limit"] == 1073741824 and info["cpus"] == 1.0


# --------------------------------------------------------------------------- validation
def _req(**kw):
    base = {"template": "postgres-16", "name": "labdb"}
    base.update(kw)
    return base


@pytest.mark.parametrize("bad, msg", [
    (_req(template="ubuntu"), "Unknown template"),
    (_req(name="Bad Name"), "Name"),
    (_req(name="-x"), "Name"),
    (_req(name="a"), "Name"),
    (_req(host_port=80), "between 1024"),
    (_req(host_port="abc"), "number"),
    (_req(memory_mb=999), "presets"),
    (_req(cpus=3), "presets"),
    (_req(gpu=True), "GPU"),
    (_req(expose_lan="yes"), "true or false"),
    (_req(image="evil/image"), "Unknown field"),
    (_req(command=["sh"]), "Unknown field"),
    (_req(env={"A": "1"}), "Unknown field"),
])
def test_validate_create_rejects(bad, msg):
    with pytest.raises(ValueError, match=msg):
        cm.validate_create(bad)


def test_validate_create_defaults():
    spec = cm.validate_create(_req())
    assert spec["container_name"] == "phonos-db-labdb"
    assert spec["host_port"] == 5433 and spec["memory_mb"] == 1024 and spec["cpus"] == 1.0
    assert spec["expose_lan"] is False and spec["gpu"] is False


def test_notebook_kernel_port_range_must_fit():
    with pytest.raises(ValueError):
        cm.validate_create({"template": "notebook-kernel", "name": "k1", "host_port": 65534})


def test_create_body_is_built_only_from_template():
    body, generated = cm.build_create_body(cm.validate_create(_req(expose_lan=True, memory_mb=2048, cpus=2)), "admin")
    assert body["Image"] == "postgres:16-alpine"
    assert set(generated) == {"POSTGRES_PASSWORD"} and len(generated["POSTGRES_PASSWORD"]) >= 20
    assert f"POSTGRES_PASSWORD={generated['POSTGRES_PASSWORD']}" in body["Env"]
    hc = body["HostConfig"]
    assert hc["PortBindings"] == {"5432/tcp": [{"HostIp": "0.0.0.0", "HostPort": "5433"}]}
    assert hc["Memory"] == 2048 * 2**20 and hc["NanoCpus"] == 2_000_000_000
    assert hc["Mounts"] == [{"Type": "volume", "Source": "phonos-db-labdb-data", "Target": "/var/lib/postgresql/data"}]
    assert "no-new-privileges:true" in hc["SecurityOpt"]
    assert "Privileged" not in hc and "Binds" not in hc
    assert body["Labels"]["phonos.managed"] == "true" and body["Labels"]["phonos.kind"] == "database"
    # Local-only binding by default.
    body2, _ = cm.build_create_body(cm.validate_create(_req()), "")
    assert body2["HostConfig"]["PortBindings"]["5432/tcp"][0]["HostIp"] == "127.0.0.1"


def test_model_templates_follow_model_library_catalog():
    ids = {t["id"] for t in cm.templates() if t["kind"] == "model"}
    assert "model-esmfold" in ids
    evo = cm.validate_create({"template": "model-evo2", "name": "evo"})
    assert evo["gpu"] is True  # GPU required by the catalog entry
    body, _ = cm.build_create_body(evo)
    assert "PHONOS_DEVICE=cuda" in body["Env"] and body["HostConfig"]["DeviceRequests"]


def test_public_templates_hide_commands():
    for t in cm.public_templates():
        assert "cmd" not in t and "env" not in t and "secrets" not in t


# --------------------------------------------------------------------------- create flow
def test_create_pulls_creates_starts_and_returns_secret_once(docker):
    spec = cm.validate_create({"template": "redis-7", "name": "cache", "host_port": 6390})
    res = cm.create(spec, "admin")
    assert ("POST", "/images/create", {"fromImage": "redis", "tag": "7-alpine"}, None) in docker.calls
    c = docker._find("phonos-db-cache")
    assert c["State"] == "running"
    assert docker.volumes["phonos-db-cache-data"] == {"phonos.managed": "true"}
    assert res["connection"]["url"].startswith("redis://:") and res["connection"]["url"].endswith("@127.0.0.1:6390/0")
    assert set(res["connection"]["secrets"]) == {"password"}


def test_create_rejects_port_clash_and_duplicate_name(docker):
    with pytest.raises(ValueError, match="8080"):
        cm.create(cm.validate_create({"template": "postgres-16", "name": "x1", "host_port": 8080}))
    cm.create(cm.validate_create({"template": "postgres-16", "name": "dup", "host_port": 5500}))
    with pytest.raises(ValueError, match="already exists"):
        cm.create(cm.validate_create({"template": "postgres-16", "name": "dup", "host_port": 5501}))


def test_create_refuses_unbuilt_images_without_recipe(docker):
    with pytest.raises(ValueError, match="docker compose"):
        cm.create(cm.validate_create({"template": "notebook-kernel", "name": "kern", "host_port": 16000}))
    assert not any(c[1] in ("/images/create", "/build") for c in docker.calls)


def test_create_cleans_up_when_start_fails(docker):
    docker.fail_start = "port is already allocated"
    with pytest.raises(cm.DockerError, match="could not start"):
        cm.create(cm.validate_create({"template": "postgres-16", "name": "bad", "host_port": 5600}))
    assert docker._find("phonos-db-bad") is None


def test_pull_error_in_stream_is_reported(docker):
    docker.pull_error = "manifest unknown"
    with pytest.raises(cm.DockerError, match="manifest unknown"):
        cm.create(cm.validate_create({"template": "pgvector-16", "name": "vec", "host_port": 5700}))


def test_remove_keeps_data_unless_asked(docker):
    cm.create(cm.validate_create({"template": "postgres-16", "name": "keep", "host_port": 5800}))
    r = cm.remove("phonos-db-keep")
    assert r["kept_volumes"] == ["phonos-db-keep-data"] and "phonos-db-keep-data" in docker.volumes
    cm.create(cm.validate_create({"template": "postgres-16", "name": "keep", "host_port": 5800}))
    r = cm.remove("phonos-db-keep", delete_data=True)
    assert r["removed_volumes"] == ["phonos-db-keep-data"] and "phonos-db-keep-data" not in docker.volumes


def test_remove_never_deletes_unlabelled_volumes(docker):
    docker.volumes["precious"] = {}
    docker.add("dddddddddddd4444", "phonos-db-old", {"phonos.managed": "true", "phonos.kind": "database"},
               mounts=[{"Type": "volume", "Name": "precious"}])
    r = cm.remove("phonos-db-old", delete_data=True)
    assert r["removed_volumes"] == [] and "precious" in docker.volumes


def test_create_job_masks_secrets_after_first_read(docker):
    job = cm.start_create_job(cm.validate_create({"template": "postgres-16", "name": "jobdb", "host_port": 5900}), "a")
    for _ in range(100):
        j = cm.get_job(job)
        if j["status"] != "running":
            break
        time.sleep(0.02)
    assert j["status"] == "done", j
    assert len(j["result"]["connection"]["secrets"]["password"]) >= 20
    again = cm.get_job(job)
    assert again["result"]["connection"]["secrets"]["password"] == "(shown once)"
    assert again["result"]["connection"]["url"] == ""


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


ROUTES = [
    ("GET", "/api/admin/containers"),
    ("POST", "/api/admin/containers"),
    ("GET", "/api/admin/containers/aaaaaaaaaaaa"),
    ("GET", "/api/admin/containers/aaaaaaaaaaaa/logs"),
    ("POST", "/api/admin/containers/aaaaaaaaaaaa/stop"),
    ("DELETE", "/api/admin/containers/aaaaaaaaaaaa"),
    ("GET", "/api/admin/containers/jobs/abc123"),
]


@pytest.mark.parametrize("method, url", ROUTES)
def test_routes_require_admin(flask_app, docker, method, url):
    assert _client(flask_app, None).open(url, method=method, json={}).status_code == 401
    assert _client(flask_app, 2).open(url, method=method, json={}).status_code == 403
    assert docker.containers["aaaaaaaaaaaa1111"]["State"] == "running"


@pytest.mark.parametrize("method, url", [r for r in ROUTES if r[0] != "GET"])
def test_mutating_routes_require_csrf(flask_app, docker, method, url):
    fake_app = MagicMock()
    fake_app.config = {"TESTING": False}
    with patch("phonos_app.helpers.security.current_app", fake_app):
        r = _client(flask_app, 1).open(url, method=method, json={"template": "postgres-16", "name": "zz"})
    assert r.status_code == 403 and "CSRF" in r.get_json()["message"]
    assert docker.containers["aaaaaaaaaaaa1111"]["State"] == "running"


def test_routes_happy_path(flask_app, docker):
    c = _client(flask_app, 1)
    data = c.get("/api/admin/containers?stats=1").get_json()
    assert data["docker"]["available"] is True
    assert [x["name"] for x in data["containers"]["database"]] == ["phonos-db-main"]
    assert any(t["id"] == "postgres-16" for t in data["templates"])
    assert c.post("/api/admin/containers/aaaaaaaaaaaa/stop").get_json()["action"] == "stop"
    assert c.post("/api/admin/containers/nope/stop").status_code == 404
    assert c.post("/api/admin/containers/aaaaaaaaaaaa/explode").status_code == 400
    assert "ready" in c.get("/api/admin/containers/aaaaaaaaaaaa/logs?tail=50").get_json()["logs"]
    assert c.get("/api/admin/containers/aaaaaaaaaaaa/logs?tail=x").status_code == 400
    bad = c.post("/api/admin/containers", json={"template": "postgres-16", "name": "ok1", "image": "x"})
    assert bad.status_code == 400
    r = c.post("/api/admin/containers", json={"template": "postgres-16", "name": "viaapi", "host_port": 6100})
    assert r.status_code == 202
    job_id = r.get_json()["job_id"]
    for _ in range(100):
        j = c.get(f"/api/admin/containers/jobs/{job_id}").get_json()["job"]
        if j["status"] != "running":
            break
        time.sleep(0.02)
    assert j["status"] == "done"
    assert c.delete("/api/admin/containers/phonos-db-viaapi", json={"delete_data": True}).get_json()["removed_volumes"]


def test_routes_degrade_without_docker(flask_app, tmp_path):
    cm.set_client(cm.DockerAPI(("unix", str(tmp_path / "none.sock"))))
    try:
        c = _client(flask_app, 1)
        r = c.get("/api/admin/containers")
        data = r.get_json()
        assert r.status_code == 200 and data["docker"]["available"] is False
        assert data["containers"] == {"database": [], "refdb": [], "notebook": [], "model": []}
        assert data["templates"]
        r = c.post("/api/admin/containers/aaaaaaaaaaaa/start")
        assert r.status_code == 503 and r.get_json()["docker"]["available"] is False
    finally:
        cm.set_client(None)


def test_settings_page_has_containers_panel(flask_app):
    html = _client(flask_app, 1).get("/admin/settings").get_data(as_text=True)
    assert 'data-tab="containers"' in html and 'data-panel="containers"' in html
    assert "js/admin_containers.js" in html


# =========================================================================== settings, recipes, AF3, ColabFold
@pytest.fixture
def roots(tmp_path, monkeypatch):
    """An allowed mount root with a few folders in it."""
    root = tmp_path / "srv"
    for d in ("weights", "dbs", "colabfold", ".ssh"):
        (root / d).mkdir(parents=True)
    (root / "weights" / "af3.bin.zst").write_bytes(b"x")
    os.symlink("/etc", root / "etc-link")
    monkeypatch.setenv("PHONOS_CONTAINER_MOUNT_ROOTS", str(root))
    return root


def test_template_settings_are_exposed_without_apply_rules():
    pub = {t["id"]: t for t in cm.public_templates()}
    cf = pub["colabfold-db"]
    assert cf["kind"] == "refdb" and cf["data_api"] and cf["recipe"]
    assert {s["key"] for s in cf["settings"]} == {"databases", "build_index", "data_dir"}
    assert all("apply" not in s for t in pub.values() for s in t["settings"])
    af3 = pub["model-alphafold3"]
    assert af3["gpu"] == "required" and af3["registrable"] and "Google DeepMind" in af3["license_note"]
    assert [s["key"] for s in af3["settings"]] == ["weights_dir", "db_dir"]


@pytest.mark.parametrize("value, msg", [
    ("relative/path", "absolute"),
    ("/srv/../etc", "'..'"),
    ("/etc", "must be a folder below"),
    ("/var/run/docker.sock", "must be a folder below"),
])
def test_host_path_rejects_unsafe_values(docker, roots, value, msg):
    with pytest.raises(ValueError, match=msg):
        cm.validate_host_path(value)


def test_host_path_rules(docker, roots):
    assert cm.validate_host_path(str(roots / "weights")) == str(roots / "weights")
    assert cm.validate_host_path("") == ""
    with pytest.raises(ValueError, match="hidden"):
        cm.validate_host_path(str(roots / ".ssh"))
    with pytest.raises(ValueError, match="does not exist"):
        cm.validate_host_path(str(roots / "missing"))
    with pytest.raises(ValueError, match="outside"):
        cm.validate_host_path(str(roots / "etc-link"))
    with pytest.raises(ValueError, match="must be a folder below"):
        cm.validate_host_path(str(roots))  # the root itself is not allowed, only folders below it


def test_host_path_refuses_phonos_install(docker, monkeypatch):
    monkeypatch.setenv("PHONOS_CONTAINER_MOUNT_ROOTS", os.path.dirname(cm.REPO_ROOT))
    with pytest.raises(ValueError, match="installation"):
        cm.validate_host_path(os.path.join(cm.REPO_ROOT, "deploy"))


@pytest.mark.parametrize("settings, msg", [
    ({"databases": ["uniref30", "evil"]}, "unknown option"),
    ({"databases": []}, "at least one"),
    ({"build_index": "yes"}, "true or false"),
    ({"data_dir": "/etc"}, "must be a folder below"),
    ({"command": "rm -rf /"}, "Unknown setting"),
])
def test_settings_validation(docker, roots, settings, msg):
    with pytest.raises(ValueError, match=msg):
        cm.validate_create({"template": "colabfold-db", "name": "cf", "settings": settings})


def test_colabfold_settings_become_env_and_bind_mount(docker, roots):
    spec = cm.validate_create({"template": "colabfold-db", "name": "cf", "gpu": True, "settings": {
        "databases": ["pdb100", "uniref30"], "build_index": False, "data_dir": str(roots / "colabfold")}})
    assert spec["settings"]["databases"] == ["uniref30", "pdb100"]  # canonical order
    body, _ = cm.build_create_body(spec)
    env = dict(e.split("=", 1) for e in body["Env"])
    assert env == {"PHONOS_DEVICE": "cuda", "PHONOS_DATABASES": "uniref30,pdb100", "PHONOS_BUILD_INDEX": "0"}
    assert body["HostConfig"]["Mounts"] == [{"Type": "bind", "Source": str(roots / "colabfold"), "Target": "/data",
                                             "ReadOnly": False}]  # host folder replaces the default volume
    assert body["Image"] == "phonos/db-colabfold:cuda"
    assert body["Labels"]["phonos.setting.databases"] == "uniref30,pdb100"
    # Without a folder: a labelled Docker volume.
    body2, _ = cm.build_create_body(cm.validate_create({"template": "colabfold-db", "name": "cf2"}))
    assert body2["HostConfig"]["Mounts"][0]["Type"] == "volume" and body2["Image"] == "phonos/db-colabfold:cpu"


def test_postgres_and_redis_settings(docker):
    body, _ = cm.build_create_body(cm.validate_create({"template": "postgres-16", "name": "pg",
                                                       "settings": {"max_connections": "200"}}))
    assert body["Cmd"] == ["postgres", "-c", "max_connections=200", "-c", "shared_buffers=128MB"]
    with pytest.raises(ValueError, match="choose one of"):
        cm.validate_create({"template": "postgres-16", "name": "pg", "settings": {"max_connections": "1; DROP"}})
    body, _ = cm.build_create_body(cm.validate_create({"template": "redis-7", "name": "rd",
                                                       "settings": {"maxmemory_policy": "allkeys-lru"}}))
    assert "REDIS_POLICY=allkeys-lru" in body["Env"]


def test_alphafold3_needs_mounted_weights_and_mounts_read_only(docker, roots):
    with pytest.raises(ValueError, match="weights folder.*required"):
        cm.validate_create({"template": "model-alphafold3", "name": "af3"})
    spec = cm.validate_create({"template": "model-alphafold3", "name": "af3", "settings": {
        "weights_dir": str(roots / "weights"), "db_dir": str(roots / "dbs")}})
    assert spec["gpu"] is True
    body, _ = cm.build_create_body(spec)
    binds = {m["Target"]: m for m in body["HostConfig"]["Mounts"] if m["Type"] == "bind"}
    assert binds["/root/models"] == {"Type": "bind", "Source": str(roots / "weights"), "Target": "/root/models", "ReadOnly": True}
    assert binds["/root/public_databases"]["ReadOnly"] is True
    assert body["HostConfig"]["DeviceRequests"] and body["Image"] == "phonos/model-alphafold3:latest"


def test_alphafold3_catalog_entry_is_wired_into_registry():
    from phonos_app.helpers.model_catalog import CATALOG_BY_ID, RUN_SPECS

    m = CATALOG_BY_ID["alphafold3"]
    assert m["containers"] and m["deployable"]  # deployable via Model Library (authorized download) or Containers (bind mount)
    assert RUN_SPECS["alphafold3"]["output"] == "cif"
    assert (MODELS_DIR / "alphafold3" / "Dockerfile").is_file()
    assert f'"{m["api_path"]}"' in (MODELS_DIR / "alphafold3" / "server.py").read_text()
    dockerfile = (MODELS_DIR / "alphafold3" / "Dockerfile").read_text()
    assert "af3.bin" not in dockerfile.split("FROM", 1)[1].replace("af3.bin(.zst)", "")  # no weight download step
    assert "HEALTHCHECK" in dockerfile and "common/phonos_server.py" in dockerfile


def test_create_builds_missing_image_from_recipe(docker, roots):
    spec = cm.validate_create({"template": "model-alphafold3", "name": "af3", "host_port": 8311,
                               "settings": {"weights_dir": str(roots / "weights")}})
    res = cm.create(spec, "admin")
    build = docker.builds[0]
    assert build["params"]["t"] == "phonos/model-alphafold3:latest"
    assert build["params"]["dockerfile"] == "alphafold3/Dockerfile"
    assert json.loads(build["params"]["buildargs"]) == {"DEVICE": "cuda"}
    assert build["content_type"] == "application/x-tar"
    assert "alphafold3/Dockerfile" in build["files"] and "common/phonos_server.py" in build["files"]
    assert not any("__pycache__" in f or f.endswith(".pyc") for f in build["files"])
    assert docker._find("phonos-model-af3")["State"] == "running" and res["name"] == "phonos-model-af3"


def test_build_failure_is_reported(docker):
    docker.fail_build = "unable to clone"
    with pytest.raises(cm.DockerError, match="Build failed: unable to clone"):
        cm.create(cm.validate_create({"template": "colabfold-db", "name": "cf", "host_port": 8130}))
    assert docker._find("phonos-ref-cf") is None


def test_recipe_tar_stays_inside_deploy():
    with pytest.raises(ValueError):
        cm._recipe_tar("../../etc")


# --------------------------------------------------------------------------- reconfigure
def _make_pg(docker, name="cfgdb", port=6200):
    cm.create(cm.validate_create({"template": "postgres-16", "name": name, "host_port": port}), "admin")
    return docker._find(f"phonos-db-{name}")


def test_current_config_round_trips(docker):
    _make_pg(docker)
    cfg = cm.current_config("phonos-db-cfgdb")
    assert cfg["name"] == "cfgdb" and cfg["host_port"] == 6200 and cfg["memory_mb"] == 1024
    assert cfg["settings"] == {"max_connections": "100", "shared_buffers": "128MB"}
    with pytest.raises(ValueError, match="Model Library"):
        cm.current_config("phonos-model-esmfold")


def test_reconfigure_modes(docker):
    _make_pg(docker)
    assert cm.plan_reconfigure("phonos-db-cfgdb", {})[2] == "none"
    old, spec, mode = cm.plan_reconfigure("phonos-db-cfgdb", {"memory_mb": 2048, "cpus": 2})
    assert mode == "live"
    cm.apply_live("phonos-db-cfgdb", spec)
    assert docker._find("phonos-db-cfgdb")["update"]["Memory"] == 2048 * 2**20
    assert cm.plan_reconfigure("phonos-db-cfgdb", {"settings": {"max_connections": "500"}})[2] == "recreate"
    assert cm.plan_reconfigure("phonos-db-cfgdb", {"host_port": 6201})[2] == "recreate"
    with pytest.raises(ValueError, match="Unknown field"):
        cm.plan_reconfigure("phonos-db-cfgdb", {"template": "redis-7"})
    with pytest.raises(ValueError, match="Unknown field"):
        cm.plan_reconfigure("phonos-db-cfgdb", {"name": "other"})


def test_recreate_keeps_password_and_volume(docker):
    old = _make_pg(docker)
    old_pw = [e for e in old["body"]["Env"] if e.startswith("POSTGRES_PASSWORD=")][0]
    _, spec, _ = cm.plan_reconfigure("phonos-db-cfgdb", {"settings": {"max_connections": "500"}, "host_port": 6205})
    res = cm.recreate("phonos-db-cfgdb", spec, "admin")
    new = docker._find("phonos-db-cfgdb")
    assert new["Id"] != old["Id"] and res["mode"] == "recreate"
    assert old_pw in new["body"]["Env"]
    assert "max_connections=500" in new["body"]["Cmd"]
    assert new["body"]["HostConfig"]["PortBindings"]["5432/tcp"][0]["HostPort"] == "6205"
    assert new["body"]["HostConfig"]["Mounts"][0]["Source"] == "phonos-db-cfgdb-data"
    assert old["Id"] not in docker.containers  # old one removed only after the new one started


def test_failed_recreate_restores_old_container(docker):
    old = _make_pg(docker)
    _, spec, _ = cm.plan_reconfigure("phonos-db-cfgdb", {"settings": {"max_connections": "500"}})
    docker.fail_start = "port is already allocated"
    with pytest.raises(cm.DockerError):
        cm.recreate("phonos-db-cfgdb", spec, "admin")
    assert docker._find("phonos-db-cfgdb")["Id"] == old["Id"]
    assert docker.containers[old["Id"]]["Names"] == ["/phonos-db-cfgdb"]


def test_recreate_port_clash_checked_before_touching_old(docker):
    old = _make_pg(docker)
    _, spec, _ = cm.plan_reconfigure("phonos-db-cfgdb", {"host_port": 8080})
    with pytest.raises(ValueError, match="8080"):
        cm.recreate("phonos-db-cfgdb", spec)
    assert docker.containers[old["Id"]]["State"] == "running"


# --------------------------------------------------------------------------- data API + registration
def _make_cf(docker, roots):
    cm.create(cm.validate_create({"template": "colabfold-db", "name": "cf", "host_port": 8125,
                                  "settings": {"data_dir": str(roots / "colabfold")}}))
    return docker._find("phonos-ref-cf")


def test_data_status_and_initialise_proxy(docker, roots):
    _make_cf(docker, roots)
    seen = []

    def fake_http(method, url, body=None, timeout=5.0):
        seen.append((method, url))
        if url.endswith("/v1/status"):
            return 200, {"databases": [{"id": "uniref30", "state": "missing"}], "disk_used_bytes": 10, "ready": False}
        return 200, {"started": True}

    with patch.object(cm, "_http_json", fake_http):
        st = cm.data_status("phonos-ref-cf")
        assert st["available"] and st["databases"][0]["state"] == "missing"
        assert cm.data_initialise("phonos-ref-cf") == {"started": True}
    assert seen == [("GET", "http://127.0.0.1:8125/v1/status"), ("POST", "http://127.0.0.1:8125/v1/init")]


def test_data_api_only_for_database_templates(docker):
    with pytest.raises(ValueError, match="no database status"):
        cm.data_status("phonos-db-main")


def test_data_status_when_stopped(docker, roots):
    c = _make_cf(docker, roots)
    c["State"] = "exited"
    assert cm.data_status("phonos-ref-cf")["available"] is False
    with pytest.raises(ValueError, match="Start the container"):
        cm.data_initialise("phonos-ref-cf")


def test_register_model_requires_health_and_registers(docker, roots):
    cm.create(cm.validate_create({"template": "model-alphafold3", "name": "af3", "host_port": 8311,
                                  "settings": {"weights_dir": str(roots / "weights")}}))
    with patch.object(cm, "_http_json", return_value=(503, {"status": "loading", "error": "weights not found"})):
        with pytest.raises(ValueError, match="weights not found"):
            cm.register_model("phonos-model-af3", object(), 1)
    with patch.object(cm, "_http_json", return_value=(200, {"status": "ready"})), \
            patch("phonos_app.helpers.model_deploy._register_custom_model", return_value=42) as reg:
        out = cm.register_model("phonos-model-af3", "db", 1)
    assert out["custom_model_id"] == 42
    assert out["url"] == "http://127.0.0.1:8311/biology/deepmind/alphafold3/predict"
    assert reg.call_args[0][1]["id"] == "alphafold3"
    with pytest.raises(ValueError, match="Only model-server"):
        cm.register_model("phonos-db-main", "db", 1)


# --------------------------------------------------------------------------- recipe servers


def _load(path, name, stub_server=False):
    import importlib.util
    import types
    if stub_server:
        stub = types.ModuleType("phonos_server")
        stub.DEVICE = "cuda"
        stub.create_app = lambda *a, **k: None
        sys.modules["phonos_server"] = stub
    try:
        spec = importlib.util.spec_from_file_location(name, path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.modules.pop("phonos_server", None)


@pytest.fixture
def af3(tmp_path, monkeypatch):
    mod = _load(MODELS_DIR / "alphafold3" / "server.py", "af3_server", stub_server=True)
    monkeypatch.setattr(mod, "MODELS", str(tmp_path / "models"))
    monkeypatch.setattr(mod, "DB_DIR", str(tmp_path / "dbs"))
    (tmp_path / "models").mkdir()
    (tmp_path / "dbs").mkdir()
    return mod


def test_af3_refuses_to_start_without_weights(af3, tmp_path):
    with pytest.raises(RuntimeError, match="never downloads"):
        af3.load()
    (tmp_path / "models" / "af3.bin.zst").write_bytes(b"x")
    af3.load()


@pytest.mark.parametrize("body, msg", [
    ({}, "Provide"),
    ({"sequence": "MKT1"}, "invalid protein"),
    ({"sequences": [{"protein": {"id": "a1", "sequence": "MKT"}}]}, "chain id"),
    ({"sequences": [{"protein": {"id": "A", "sequence": "MK"}}, {"protein": {"id": "A", "sequence": "MK"}}]}, "unique"),
    ({"sequences": [{"ligand": {"id": "B", "smiles": "C C; rm"}}]}, "ligand"),
    ({"sequence": "MKT", "model_seeds": ["1"]}, "model_seeds"),
    ({"sequences": [{"virus": {"id": "A"}}]}, "unknown entity"),
    ({"sequence": "MKT", "run_data_pipeline": True}, "databases"),
])
def test_af3_validates_input(af3, body, msg):
    with pytest.raises(ValueError, match=msg):
        af3.build_input(body)


def test_af3_msa_free_without_databases_and_command(af3, tmp_path):
    fold, pipeline = af3.build_input({"sequence": "mkt ay", "ligand_smiles": "CCO", "name": "my job!"})
    assert pipeline is False and fold["name"] == "my_job_"
    prot = fold["sequences"][0]["protein"]
    assert prot == {"id": "A", "sequence": "MKTAY", "unpairedMsa": "", "pairedMsa": "", "templates": []}
    assert fold["sequences"][1] == {"ligand": {"id": "B", "smiles": "CCO"}}
    cmd = af3.command("/w/in.json", "/w/out", False)
    assert "--norun_data_pipeline" in cmd and f"--model_dir={af3.MODELS}" in cmd and not any(c.startswith("--db_dir") for c in cmd)
    (tmp_path / "dbs" / "uniref90.fasta").write_text(">x\n")
    fold, pipeline = af3.build_input({"sequence": "MKT"})
    assert pipeline is True and "unpairedMsa" not in fold["sequences"][0]["protein"]
    assert f"--db_dir={af3.DB_DIR}" in af3.command("/w/in.json", "/w/out", True)


def test_af3_infer_returns_top_model(af3, monkeypatch):
    def fake_run(cmd, **_):
        out = [c.split("=", 1)[1] for c in cmd if c.startswith("--output_dir=")][0]
        os.makedirs(os.path.join(out, "job"))
        with open(os.path.join(out, "job", "job_model.cif"), "w") as fh:
            fh.write("data_job\n")
        with open(os.path.join(out, "job", "job_summary_confidences.json"), "w") as fh:
            json.dump({"ranking_score": 0.9}, fh)
        return MagicMock(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(af3.subprocess, "run", fake_run)
    out = af3.infer({"sequence": "MKT", "name": "job"})
    assert out["structures"][0] == {"format": "mmcif", "structure": "data_job\n"}
    assert out["confidences"]["ranking_score"] == 0.9


@pytest.fixture
def cfdb(tmp_path, monkeypatch):
    mod = _load(DBS_DIR / "colabfold" / "server.py", "cf_server")
    monkeypatch.setattr(mod, "DATA", str(tmp_path))
    mod.STATE.update(running=False, step="", error="", current=None)
    return mod


def test_colabfold_steps_mirror_setup_databases(cfdb, monkeypatch):
    monkeypatch.setenv("PHONOS_BUILD_INDEX", "1")
    u = cfdb.steps_for("uniref30")
    assert u[0] == ("fetch", "uniref30_2302.db.tar.gz")
    assert ("run", ["mmseqs", "createindex", "uniref30_2302_db", "tmp1", "--remove-tmp-files", "1"]) in u
    monkeypatch.setenv("PHONOS_BUILD_INDEX", "0")
    assert not any(s[0] == "run" and s[1][1] == "createindex" for s in cfdb.steps_for("envdb"))
    monkeypatch.setenv("PHONOS_DEVICE", "cuda")
    monkeypatch.setenv("PHONOS_BUILD_INDEX", "1")
    assert "--index-subset" in cfdb.steps_for("pdb100")[-1][1]
    assert cfdb.steps_for("pdb_mmcif")[1][1][0] == "rsync"


def test_colabfold_initialise_only_selected_and_writes_markers(cfdb, monkeypatch, tmp_path):
    monkeypatch.setenv("PHONOS_DATABASES", "pdb100,bogus")
    done = []
    monkeypatch.setattr(cfdb, "_fetch", lambda name: done.append(("fetch", name)))
    monkeypatch.setattr(cfdb, "_run", lambda cmd, step: done.append(("run", cmd[1])))
    st = cfdb.status()
    assert st["ready"] is False and [d["id"] for d in st["databases"] if d["selected"]] == ["pdb100"]
    assert cfdb.initialise() is True
    assert ("fetch", "pdb100_230517.fasta.gz") in done and not any("uniref" in str(x) for x in done)
    assert (tmp_path / "PDB100_READY").exists()
    st = cfdb.status()
    assert st["ready"] is True and st["error"] == ""
    done.clear()
    cfdb.initialise()  # idempotent: ready databases are skipped
    assert done == []


def test_colabfold_failure_is_reported(cfdb, monkeypatch):
    monkeypatch.setenv("PHONOS_DATABASES", "envdb")
    monkeypatch.setattr(cfdb, "_fetch", lambda name: (_ for _ in ()).throw(RuntimeError("404 Not Found")))
    cfdb.initialise()
    st = cfdb.status()
    assert "404" in st["error"] and [d["state"] for d in st["databases"] if d["id"] == "envdb"] == ["failed"]


def test_colabfold_search_validates(cfdb):
    with pytest.raises(ValueError, match="protein sequence"):
        cfdb.search({"sequence": "MKT; rm -rf"})
    with pytest.raises(ValueError, match="not initialised"):
        cfdb.search({"sequence": "MKT"})


# --------------------------------------------------------------------------- new routes
NEW_ROUTES = [
    ("GET", "/api/admin/containers/aaaaaaaaaaaa/settings"),
    ("PUT", "/api/admin/containers/aaaaaaaaaaaa/settings"),
    ("GET", "/api/admin/containers/aaaaaaaaaaaa/data"),
    ("POST", "/api/admin/containers/aaaaaaaaaaaa/data/init"),
    ("POST", "/api/admin/containers/aaaaaaaaaaaa/register"),
]


@pytest.mark.parametrize("method, url", NEW_ROUTES)
def test_new_routes_require_admin(flask_app, docker, method, url):
    assert _client(flask_app, None).open(url, method=method, json={}).status_code == 401
    assert _client(flask_app, 2).open(url, method=method, json={}).status_code == 403


@pytest.mark.parametrize("method, url", [r for r in NEW_ROUTES if r[0] != "GET"])
def test_new_mutating_routes_require_csrf(flask_app, docker, method, url):
    fake_app = MagicMock()
    fake_app.config = {"TESTING": False}
    with patch("phonos_app.helpers.security.current_app", fake_app):
        r = _client(flask_app, 1).open(url, method=method, json={})
    assert r.status_code == 403


def test_settings_routes(flask_app, docker):
    c = _client(flask_app, 1)
    _make_pg(docker, "routedb", 6300)
    cfg = c.get("/api/admin/containers/phonos-db-routedb/settings").get_json()["config"]
    assert cfg["settings"]["max_connections"] == "100"
    r = c.put("/api/admin/containers/phonos-db-routedb/settings", json={"memory_mb": 2048})
    assert r.get_json()["mode"] == "live"
    r = c.put("/api/admin/containers/phonos-db-routedb/settings", json={"settings": {"max_connections": "x"}})
    assert r.status_code == 400
    r = c.put("/api/admin/containers/phonos-db-routedb/settings", json={"settings": {"max_connections": "200"}})
    assert r.status_code == 202
    job_id = r.get_json()["job_id"]
    for _ in range(100):
        j = c.get(f"/api/admin/containers/jobs/{job_id}").get_json()["job"]
        if j["status"] != "running":
            break
        time.sleep(0.02)
    assert j["status"] == "done", j
    assert "max_connections=200" in docker._find("phonos-db-routedb")["body"]["Cmd"]
    assert c.get("/api/admin/containers/phonos-model-esmfold/settings").status_code == 400
    assert c.post("/api/admin/containers/phonos-db-main/register").status_code == 400
    assert c.get("/api/admin/containers/phonos-db-main/data").status_code == 400


def test_route_remove_model_library_container_clears_deployment(flask_app, docker, monkeypatch):
    from phonos_app.helpers import model_deploy as md
    import phonos_app.helpers as helpers

    calls = []
    monkeypatch.setattr(helpers, "get_db", lambda: "DB")
    monkeypatch.setattr(md, "stop_using", lambda db, mid: calls.append(("stop_using", db, mid)))
    monkeypatch.setattr(md, "list_deployments", lambda db: {"esmfold": {"target": "local"}})
    monkeypatch.setattr(md, "_save_deployment", lambda db, mid, data: calls.append(("save", mid, data)))
    c = _client(flask_app, 1)
    r = c.delete("/api/admin/containers/phonos-model-esmfold", json={})
    assert r.status_code == 200 and r.get_json()["managed_by"] == "model_library"
    assert calls == [("stop_using", "DB", "esmfold"), ("save", "esmfold", None)]


def test_model_container_passes_torch_cuda_on_blackwell_and_sets_extra_hosts(docker, monkeypatch):
    from phonos_app.helpers import model_catalog as mc

    monkeypatch.setattr(mc, "detect_gpus", lambda: [{"name": "RTX PRO 6000", "compute_capability": "12.0"}])
    spec = cm.validate_create({"template": "model-ligandmpnn", "name": "lig", "host_port": 8314, "gpu": True})
    cm.create(spec, "admin")
    build = docker.builds[0]
    assert json.loads(build["params"]["buildargs"]) == {"DEVICE": "cuda", "TORCH_CUDA": "cu128"}
    created = docker._find("phonos-model-lig")
    assert created["body"]["HostConfig"]["ExtraHosts"] == ["host.docker.internal:host-gateway"]
