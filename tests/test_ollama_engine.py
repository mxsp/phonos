"""Model Library -> Ollama: engine container, downloads, chat, Copilot hook-up.

No Docker and no Ollama are contacted: the fake Docker Engine of the container tests stands in for the
daemon, and a small HTTP server speaks the part of the Ollama API that Phonos uses.

    .venv/bin/python -m pytest tests/test_ollama_engine.py -q
"""
import json
import os
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from tests.test_container_manager import FakeDocker, _client, flask_app  # noqa: E402,F401
from phonos_app.helpers import container_manager as cm  # noqa: E402
from phonos_app.helpers import library_storage, library_templates, resource_guard  # noqa: E402
from phonos_app.helpers import ollama_catalog as catalog  # noqa: E402
from phonos_app.helpers import ollama_engine as engine  # noqa: E402

GB = 10 ** 9
LAYER = "sha256:aa"


class FakeOllama:
    """Installed models, pull events and chat answers of a pretend Ollama."""

    def __init__(self):
        self.models = {"qwen3:0.6b": 520_000_000}
        self.requests = []
        self.pull_events = None
        self.silent = False       # the OpenAI endpoint fails
        self.hold = None          # an Event: the pull waits for it after the first progress line
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _json(self, code, body):
                raw = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _handle(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"null")
                outer.requests.append((self.command, self.path, body))
                if self.path == "/api/version":
                    return self._json(200, {"version": "0.40.21"})
                if self.path == "/api/tags":
                    return self._json(200, {"models": [{"name": k, "size": v, "digest": "d", "details": {"parameter_size": "1B"}}
                                                       for k, v in outer.models.items()]})
                if self.path == "/api/ps":
                    return self._json(200, {"models": [{"name": "qwen3:0.6b"}]})
                if self.path == "/api/show":
                    return self._json(200, {"capabilities": ["completion", "tools"]})
                if self.path == "/api/generate":
                    return self._json(200, {"done": True})
                if self.path == "/api/delete":
                    if outer.models.pop(body["model"], None) is None:
                        return self._json(404, {"error": "model 'x' not found"})
                    return self._json(200, {})
                if self.path == "/v1/models":
                    return self._json(200, {"data": [{"id": k} for k in outer.models]})
                if self.path == "/v1/chat/completions" and outer.silent:
                    return self._json(500, {"error": {"message": "model runner has unexpectedly stopped"}})
                if self.path == "/v1/chat/completions":
                    raw = b'data: {"choices":[{"delta":{"content":"ready"}}]}\n\ndata: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return None
                self.send_response(200)
                self.end_headers()
                if self.path == "/api/pull":
                    events = outer.pull_events or [
                        {"status": "pulling manifest"},
                        {"status": "pulling aa", "digest": LAYER, "total": 1000, "completed": 400},
                        {"status": "pulling aa", "digest": LAYER, "total": 1000, "completed": 1000},
                        {"status": "verifying sha256 digest"}, {"status": "success"}]
                    for i, e in enumerate(events):
                        self.wfile.write(json.dumps(e).encode() + b"\n")
                        self.wfile.flush()
                        if i == 1 and outer.hold:
                            outer.hold.wait(10)
                elif self.path == "/api/chat":
                    for e in ({"message": {"thinking": "hm"}}, {"message": {"content": "Hel"}}, {"message": {"content": "lo"}},
                              {"message": {"content": ""}, "done": True, "eval_count": 20, "eval_duration": 2_000_000_000}):
                        self.wfile.write(json.dumps(e).encode() + b"\n")

            do_GET = do_POST = do_DELETE = _handle

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture()
def docker(monkeypatch, tmp_path):
    fake = FakeDocker()
    real = fake.request

    def request(method, path, params=None, body=None, timeout=None):
        if path == "/info":
            return 200, json.dumps({"MemTotal": 16 * 1024 ** 3, "NCPU": 8, "DockerRootDir": str(tmp_path)}).encode()
        return real(method, path, params, body, timeout)

    fake.request = request
    cm.set_client(fake)
    monkeypatch.setattr(engine, "_hardware", lambda: {"gpus": [], "vram_bytes": 0, "total": 16 * 1024 ** 3, "ncpu": 8,
                                                      "cap": resource_guard.safe_cap(16 * 1024 ** 3)})
    monkeypatch.setattr(library_storage, "usage", lambda folder="": {
        "free_bytes": 50 * GB, "total_bytes": 100 * GB, "limited_by": None, "usable_bytes": 46 * GB, "reserve_bytes": 4 * GB})
    monkeypatch.setattr(engine.autostart, "_path", lambda: str(tmp_path / "autostart.json"))
    cm._JOBS.clear()
    engine._PULLS.clear()
    engine._CAPS.clear()
    yield fake
    cm.set_client(None)
    cm._JOBS.clear()
    engine._PULLS.clear()


def _wait_job(job_id):
    for _ in range(200):
        job = cm.get_job(job_id)
        if job["status"] != "running":
            return job
        time.sleep(0.02)
    raise AssertionError("job did not finish")


def _wait_pull(name, timeout=8):
    end = time.time() + timeout
    while time.time() < end:
        p = next(p for p in engine.pulls() if p["name"] == name)
        if p["state"] != "running":
            return p
        time.sleep(0.02)
    raise AssertionError("pull did not finish")


@pytest.fixture()
def ollama(docker, monkeypatch):
    """An installed, running engine whose API is the fake Ollama."""
    fake = FakeOllama()
    monkeypatch.setenv("PHONOS_OLLAMA_PORT", str(fake.port))
    assert _wait_job(engine.install({"memory_mb": 4096}))["status"] == "done"
    monkeypatch.setattr(engine, "_manifest_bytes", lambda name: 1000)
    yield fake
    if fake.hold:
        fake.hold.set()
    fake.close()


# --------------------------------------------------------------------------- recipe and container
def test_recipe_pins_version_and_checksums_and_skips_nvidia_on_cpu():
    text = open(os.path.join(ROOT, "deploy/ollama/Dockerfile"), encoding="utf-8").read()
    assert f"ARG OLLAMA_VERSION={library_templates.OLLAMA_VERSION}\n" in text
    assert len(re.findall(r"ARG SHA256_\w+=[0-9a-f]{64}\n", text)) == 2
    assert f"download/v{library_templates.OLLAMA_VERSION}/sha256sum.txt" in text  # where the sums come from
    assert "--exclude='*cuda_*'" in text and 'if [ "$got" != "$want" ]' in text
    assert "USER 10001:10001" in text


def test_engine_container_is_local_hardened_and_offline(docker):
    job = _wait_job(engine.install({"memory_mb": 4096, "settings": {"context_length": "8192"}}))
    assert job["status"] == "done", job
    body = docker._find("phonos-model-ollama")["body"]
    host = body["HostConfig"]
    assert host["PortBindings"]["11434/tcp"][0] == {"HostIp": "127.0.0.1", "HostPort": "18434"}
    assert host["CapDrop"] == ["ALL"] and host["ReadonlyRootfs"] is True and not host.get("Privileged")
    assert "no-new-privileges:true" in host["SecurityOpt"]
    assert host["Memory"] == host["MemorySwap"] == 4 * 1024 ** 3
    assert [(m["Source"], m["Target"]) for m in host["Mounts"]] == [("phonos-ollama-models", "/models")]
    assert "OLLAMA_NO_CLOUD=1" in body["Env"] and "OLLAMA_CONTEXT_LENGTH=8192" in body["Env"]
    assert "DeviceRequests" not in host
    assert body["Image"].startswith(f"phonos/ollama:{library_templates.OLLAMA_VERSION}-") and body["Image"].endswith("-cpu")


def test_engine_cannot_be_exposed_or_duplicated(docker):
    with pytest.raises(ValueError, match="this server only"):
        cm.validate_create({"template": "ollama", "expose_lan": True})
    assert cm.validate_create({"template": "ollama", "name": "second"})["container_name"] == "phonos-model-ollama"
    _wait_job(engine.install({"memory_mb": 4096}))
    with pytest.raises(ValueError, match="already installed"):
        engine.install({})
    with pytest.raises(ValueError, match="this server only"):
        cm.plan_reconfigure("phonos-model-ollama", {"expose_lan": True})


def test_install_is_refused_when_the_disk_would_fill(docker, monkeypatch):
    monkeypatch.setattr(library_storage, "usage", lambda folder="": {
        "free_bytes": 4.2 * GB, "total_bytes": 250 * GB, "limited_by": "C:", "usable_bytes": 0.2 * GB, "reserve_bytes": 4 * GB})
    with pytest.raises(library_storage.NotEnoughSpace, match="on C:"):
        engine.install({"memory_mb": 4096})
    assert not docker._find("phonos-model-ollama") and not docker.builds


def test_a_memory_limit_that_does_not_fit_is_refused_at_once(docker):
    docker.add("dddddddddddd4444", "phonos-model-big", {"phonos.model": "big"}, state="running")
    docker.containers["dddddddddddd4444"]["body"] = {"HostConfig": {"Memory": 10 * 1024 ** 3}}
    with pytest.raises(ValueError, match="Stop another model first"):
        engine.install({"memory_mb": 8192})
    assert not cm._JOBS and not docker.builds


def test_default_memory_leaves_room_for_the_host():
    small = engine.defaults({"cap": int(5.5 * 1024 ** 3), "ncpu": 4, "gpus": []})
    assert small["memory_mb"] == 5 * 1024 and small["cpus"] == 4.0 and small["gpu"] is False
    beside = engine.defaults({"cap": 6 * 1024 ** 3, "committed": 1024 ** 3, "ncpu": 4, "gpus": []})
    assert beside["memory_mb"] == 5 * 1024  # another model or sandbox already reserves 1 GB
    full = engine.defaults({"cap": 6 * 1024 ** 3, "committed": 6 * 1024 ** 3, "ncpu": 4, "gpus": []})
    assert full["memory_mb"] == 2 * 1024  # offered, and refused with the reason when nothing is freed
    tiny = engine.defaults({"cap": 3 * 1024 ** 3, "ncpu": 2, "gpus": []})
    assert tiny["settings"]["context_length"] == "8192"


def test_changing_settings_keeps_the_models(ollama, docker):
    before = docker._find("phonos-model-ollama")["Id"]
    assert engine.reconfigure({"memory_mb": 4096})["mode"] == "none"
    result = engine.reconfigure({"settings": {"context_length": "32768"}})
    assert result["mode"] == "recreate" and _wait_job(result["job_id"])["status"] == "done"
    after = docker._find("phonos-model-ollama")
    assert after["Id"] != before and "OLLAMA_CONTEXT_LENGTH=32768" in after["body"]["Env"]
    assert after["body"]["HostConfig"]["Mounts"][0]["Source"] == "phonos-ollama-models"
    assert "phonos-ollama-models" in docker.volumes


def test_a_changed_recipe_is_offered_as_an_update(ollama, docker, monkeypatch):
    docker._find("phonos-model-ollama")["Image"] = engine.status()["config"] and cm._image_ref(cm.get_template("ollama"))
    assert engine.status()["update_available"] is False
    monkeypatch.setattr(library_templates, "recipe_digest", lambda recipe: "newnewne")
    assert engine.status()["update_available"] is True


# --------------------------------------------------------------------------- names
@pytest.mark.parametrize("typed,clean", [
    ("qwen3", "qwen3:latest"), ("qwen3:4b", "qwen3:4b"), (" ollama run llama3.2:3b ", "llama3.2:3b"),
    ("https://ollama.com/library/gemma3:1b", "gemma3:1b"), ("user/model:tag", "user/model:tag"),
    ("huggingface.co/bartowski/Llama-3.2-1B-Instruct-GGUF:Q4_K_M", "hf.co/bartowski/Llama-3.2-1B-Instruct-GGUF:Q4_K_M"),
    ("https://hf.co/a/b", "hf.co/a/b:latest")])
def test_model_names(typed, clean):
    assert catalog.clean_name(typed) == clean


@pytest.mark.parametrize("bad", ["", "evil.example/x", "10.0.0.5/x:1", "localhost:5000/x/y", "a/../b", "a b", "hf.co/x",
                                 "gpt-oss:120b-cloud", "kimi:cloud", "a/b/c", "-x", "http://10.0.0.1/x", "x:" + "y" * 200, None])
def test_other_registries_and_cloud_models_are_refused(bad):
    with pytest.raises(ValueError):
        catalog.clean_name(bad)


def test_catalog_is_consistent():
    names = [m["name"] for m in catalog.CATALOG]
    assert len(names) == len(set(names)) >= 20
    for m in catalog.CATALOG:
        assert catalog.clean_name(m["name"]) == m["name"] and m["size_bytes"] > 10 ** 8 and m["about"]
        assert m["requires_acceptance"] == bool(m["terms_url"])
    assert all(catalog.entry(n)["requires_acceptance"] for n in ("llama3.2:3b", "gemma3:4b", "medgemma:4b"))


def test_fit_levels():
    gib = 1024 ** 3
    small, large = int(0.5e9), int(20e9)
    assert catalog.fit(small, 16384, 4 * gib, 6 * gib)["level"] == "good"
    assert catalog.fit(int(5e9), 8192, 4 * gib, 12 * gib)["level"] == "tight"
    assert catalog.fit(int(5e9), 8192, 12 * gib, 12 * gib)["level"] == "slow"
    assert catalog.fit(large, 8192, 4 * gib, 6 * gib)["level"] == "no"
    assert catalog.fit(large, 8192, 4 * gib, 60 * gib, vram_bytes=24 * gib)["level"] == "good"
    assert catalog.need_bytes(large, 32768) > catalog.need_bytes(large, 8192)


# --------------------------------------------------------------------------- downloads
def test_pull_reports_progress_and_finishes(ollama):
    engine.start_pull("qwen3:4b")
    p = _wait_pull("qwen3:4b")
    assert (p["state"], p["percent"], p["downloaded_bytes"], p["total_bytes"]) == ("done", 100.0, 1000, 1000)
    assert ("POST", "/api/pull", {"model": "qwen3:4b", "stream": True}) in ollama.requests


def test_pull_can_be_cancelled_and_only_one_runs(ollama):
    ollama.hold = threading.Event()
    engine.start_pull("qwen3:4b")
    with pytest.raises(ValueError, match="already being downloaded"):
        engine.start_pull("qwen3:4b")
    with pytest.raises(ValueError, match="One at a time"):
        engine.start_pull("qwen3:8b")
    with pytest.raises(ValueError, match="being downloaded"):
        engine.update()
    assert engine.cancel_pull("qwen3:4b") is True
    ollama.hold.set()
    assert _wait_pull("qwen3:4b")["state"] == "cancelled"
    engine.dismiss_pull("qwen3:4b")
    assert engine.pulls() == []


def test_pull_that_ends_early_or_fails_is_not_called_done(ollama):
    ollama.pull_events = [{"status": "pulling manifest"}, {"status": "pulling aa", "digest": LAYER, "total": 1000, "completed": 10}]
    engine.start_pull("qwen3:4b")
    p = _wait_pull("qwen3:4b")
    assert p["state"] == "failed" and "continue where it stopped" in p["error"]
    ollama.pull_events = [{"status": "pulling manifest"}, {"error": "pull model manifest: file does not exist"}]
    engine.start_pull("qwen3:4b")
    assert "file does not exist" in _wait_pull("qwen3:4b")["error"]


def test_pull_respects_the_disk(ollama, monkeypatch):
    monkeypatch.setattr(engine, "_manifest_bytes", lambda name: 60 * GB)
    with pytest.raises(library_storage.NotEnoughSpace):
        engine.start_pull("qwen3:32b")
    # The registry did not say how large it is: the running download is stopped by its budget.
    monkeypatch.setattr(engine, "_manifest_bytes", lambda name: None)
    ollama.pull_events = [{"status": "pulling manifest"}, {"status": "pulling", "digest": LAYER, "total": 90 * GB, "completed": 1},
                          {"status": "success"}]
    engine.start_pull("user/unknown:big")
    p = _wait_pull("user/unknown:big")
    assert p["state"] == "failed" and "fill the disk" in p["error"]


# --------------------------------------------------------------------------- models and chat
def test_models_delete_and_chat(ollama):
    (m,) = engine.models()
    assert m["name"] == "qwen3:0.6b" and m["loaded"] and "tools" in m["capabilities"] and m["license"] == "Apache-2.0"
    events = list(engine.chat("qwen3:0.6b", [{"role": "user", "content": "hi"}]))
    assert events[0] == {"thinking": "hm"} and "".join(e.get("text", "") for e in events) == "Hello"
    assert events[-1] == {"done": True, "tokens": 20, "tokens_per_s": 10.0}
    engine.delete("qwen3:0.6b")
    assert engine.models() == []
    with pytest.raises(engine.EngineError, match="not found"):
        engine.delete("qwen3:0.6b")


def test_chat_input_is_checked():
    for bad in (None, [], [{"role": "system", "content": "x"}], [{"role": "user", "content": " "}], ["x"],
                [{"role": "user", "content": "x"}, {"role": "assistant", "content": "y"}],
                [{"role": "user", "content": "x" * 30_000}]):
        with pytest.raises(ValueError):
            engine.clean_messages(bad)


def test_stopped_engine_says_what_to_do(ollama, docker):
    docker._find("phonos-model-ollama")["State"] = "exited"
    with pytest.raises(engine.EngineNotRunning, match="Start it in Model Library"):
        engine.start_pull("qwen3:4b")


# --------------------------------------------------------------------------- routes
ROUTES = [("GET", "/api/admin/ollama"), ("POST", "/api/admin/ollama/engine"), ("PUT", "/api/admin/ollama/engine"),
          ("DELETE", "/api/admin/ollama/engine"), ("POST", "/api/admin/ollama/engine/start"),
          ("POST", "/api/admin/ollama/models"), ("POST", "/api/admin/ollama/models/cancel"), ("DELETE", "/api/admin/ollama/models"),
          ("POST", "/api/admin/ollama/copilot"), ("POST", "/api/admin/ollama/chat")]


@pytest.mark.parametrize("method,url", ROUTES)
def test_routes_are_admin_only(flask_app, docker, method, url):  # noqa: F811
    for user in (None, 2):
        assert _client(flask_app, user).open(url, method=method, json={}).status_code in (302, 401, 403)
    assert not docker._find("phonos-model-ollama")


def test_every_change_is_csrf_protected():
    src = open(os.path.join(ROOT, "phonos_app/routes/api_ollama.py"), encoding="utf-8").read()
    for block in src.split("@app.route(")[1:]:
        head = block.split("\ndef ")[0]
        assert "@admin_required" in head
        assert ("@csrf_protect" in head) == ('methods=["GET"]' not in head), head


def test_overview_route(flask_app, ollama):  # noqa: F811
    r = _client(flask_app, 1).get("/api/admin/ollama")
    assert r.status_code == 200, r.get_data(as_text=True)
    d = r.get_json()
    assert d["engine"]["ready"] and d["engine"]["engine_version"] == "0.40.21"
    assert [m["name"] for m in d["models"]] == ["qwen3:0.6b"]
    row = next(m for m in d["catalog"] if m["name"] == "qwen3:0.6b")
    assert row["installed"] and row["fit"]["level"] == "good"
    assert max(d["memory_presets"]) * 1024 ** 2 <= d["engine"]["cap_bytes"]
    assert r.headers["Cache-Control"] == "no-store"


def test_restricted_licence_must_be_accepted(flask_app, ollama):  # noqa: F811
    c = _client(flask_app, 1)
    r = c.post("/api/admin/ollama/models", json={"name": "llama3.2:3b"})
    assert r.status_code == 409 and "llama.com" in r.get_json()["license"]["terms_url"]
    assert engine.pulls() == []
    assert c.post("/api/admin/ollama/models", json={"name": "llama3.2:3b", "accept_license": True}).status_code == 202
    _wait_pull("llama3.2:3b")


def test_chat_route_streams_lines(flask_app, ollama):  # noqa: F811
    r = _client(flask_app, 1).post("/api/admin/ollama/chat", json={"name": "qwen3:0.6b", "messages": [{"role": "user", "content": "hi"}]})
    lines = [json.loads(x) for x in r.get_data(as_text=True).splitlines()]
    assert "".join(x.get("text", "") for x in lines) == "Hello" and lines[-1]["done"]


def test_copilot_knows_the_engine(monkeypatch):
    from phonos_app.agent import providers, settings

    preset = next(p for p in settings.PRESETS if p["id"] == engine.PROFILE_ID)
    assert preset["keyless"] and preset["base_url"] == "http://127.0.0.1:18434/v1"
    assert providers.flavor_for(preset["base_url"]) == "ollama" and settings.is_keyless_url(preset["base_url"])
    assert providers.flavor_for("http://127.0.0.1:1234/v1") == "openai"


def test_use_in_copilot_saves_only_after_a_real_answer(flask_app, ollama):  # noqa: F811
    from phonos_app.agent import settings
    from phonos_app.helpers.database import get_db

    c = _client(flask_app, 1)
    with flask_app.app_context():
        before = settings.public_settings(get_db())
    ollama.silent = True
    r = c.post("/api/admin/ollama/copilot", json={"name": "qwen3:0.6b"})
    assert r.status_code == 422, r.get_json()
    with flask_app.app_context():
        assert settings.public_settings(get_db())["base_url"] == before["base_url"]  # nothing changed
    ollama.silent = False
    r = c.post("/api/admin/ollama/copilot", json={"name": "qwen3:0.6b"})
    assert r.status_code == 200 and r.get_json()["model"] == "qwen3:0.6b", r.get_json()
    with flask_app.app_context():
        now = settings.public_settings(get_db())
    assert now["model"] == "qwen3:0.6b" and now["base_url"] == f"http://127.0.0.1:{ollama.port}/v1" and "Ollama in Phonos" in now["provider_label"]
    d = c.get("/api/admin/ollama").get_json()
    assert d["copilot"]["uses_engine"] and d["copilot"]["model"] == "qwen3:0.6b"


def test_download_offers_the_engine_to_copilot_without_changing_the_default(flask_app, ollama):  # noqa: F811
    from phonos_app.agent import settings
    from phonos_app.helpers.database import get_db

    c = _client(flask_app, 1)
    with flask_app.app_context():
        before = settings.public_settings(get_db())["model"]
    assert c.post("/api/admin/ollama/models", json={"name": "qwen3:4b"}).status_code == 202
    _wait_pull("qwen3:4b")
    with flask_app.app_context():
        profile = settings.get_profile(get_db(), engine.PROFILE_ID)
        assert profile["label"] == "Ollama in Phonos" and profile["base_url"].endswith("/v1")
        assert settings.public_settings(get_db())["model"] == before
    assert c.delete("/api/admin/ollama/engine", json={"delete_models": True}).status_code == 200
    with flask_app.app_context():
        assert settings.get_profile(get_db(), engine.PROFILE_ID) is None


def test_pandora_reasoning_and_coding_models():
    for name in ("qwen3:14b", "qwen3-coder:30b"):
        model = catalog.entry(catalog.clean_name(name))
        assert model["tools"] and model["size_bytes"] > 0
        assert catalog.license_record(name)["license"] == "Apache-2.0"
