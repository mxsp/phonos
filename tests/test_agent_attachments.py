"""Files attached to a Copilot message, large uploads, and a Stop that works while the model is silent."""
from __future__ import annotations

import base64
import io
import os
import tempfile
import threading
import time

import pytest

os.environ.setdefault("ENABLE_COPILOT", "true")

from production.database import init_db  # noqa: E402
from production.main import app  # noqa: E402
from phonos_app.helpers.database import get_db  # noqa: E402
from phonos_app.agent import attachments, bgruns, llm, locks, router, runner, workspace  # noqa: E402

PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")
PDF_MIN = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"


@pytest.fixture()
def env(monkeypatch, tmp_path):
    monkeypatch.setitem(app.config, "ENABLE_COPILOT_ENV", True)
    monkeypatch.setenv("PHONOS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(locks, "redis_client", lambda: None)
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    app.config.update(TESTING=True, DATABASE_FILE=path, DATABASE_URL="sqlite:///" + path)
    from phonos_app.agent import db as agent_db

    agent_db._READY.clear()
    with app.app_context():
        init_db()
        db = get_db()
        db.execute("INSERT INTO users (user_id, username, plan, credits, is_admin, storage_quota, storage_used) "
                   "VALUES (%s, %s, %s, %s, %s, %s, %s)", ("aadmin", "aadmin", "free", 100, 1, 10_000_000, 0))
        db.commit()
        uid = db.execute("SELECT id FROM users WHERE username = 'aadmin'").fetchone()["id"]
    client = app.test_client()
    with client.session_transaction() as session:
        session["user_id"] = uid
        session["username"] = "aadmin"
        session["is_admin"] = True
    assert client.put("/api/agent/settings", json={"base_url": "http://127.0.0.1:11434/v1", "model": "local",
                                                   "web_enabled": False, "max_steps": 3}).status_code == 200
    chat_id = client.post("/api/agent/chats", json={}).get_json()["chat"]["id"]
    yield client, uid, chat_id
    deadline = time.time() + 10
    while time.time() < deadline and (router._ACTIVE or any(not r.done for r in list(bgruns._RUNS.values()))):
        time.sleep(0.05)
    router._ACTIVE.clear()
    bgruns._RUNS.clear()
    try:
        os.unlink(path)
    except OSError:
        pass


def _capture(monkeypatch):
    seen: list[list[dict]] = []

    def fake_stream(**kwargs):
        seen.append([dict(m) for m in kwargs.get("messages") or []])
        yield {"type": "text", "text": "ok"}
        yield {"type": "done", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(runner, "stream_completion", fake_stream)
    return seen


def _upload(client, chat_id, name, data):
    return client.post("/api/agent/workspace/upload", data={"path": f"attachments/chat-{chat_id}",
                                                             "files": (io.BytesIO(data), name)},
                       content_type="multipart/form-data")


def _wait(condition, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if condition():
            return True
        time.sleep(0.03)
    return False


# -- uploads -----------------------------------------------------------------------------------------
def test_upload_limit_is_above_25_mb_and_configurable():
    assert workspace.MAX_UPLOAD_BYTES > 25 * 1024 * 1024
    assert workspace.size_label(512 * 1024 * 1024) == "512 MB"
    assert workspace.size_label(4 * 1024 ** 3) == "4 GB"


def test_upload_streams_past_the_app_wide_request_cap(env, monkeypatch):
    client, uid, chat_id = env
    monkeypatch.setitem(app.config, "MAX_CONTENT_LENGTH", 1024 * 1024)   # app-wide cap: 1 MB
    monkeypatch.setattr(workspace, "MAX_UPLOAD_BYTES", 4 * 1024 * 1024)
    big = os.urandom(2 * 1024 * 1024)
    ok = _upload(client, chat_id, "big.bin", big)
    assert ok.status_code == 200, ok.get_json()
    assert ok.get_json()["files"][0]["bytes"] == len(big)
    too_big = _upload(client, chat_id, "huge.bin", os.urandom(5 * 1024 * 1024))
    assert too_big.status_code in (400, 413, 422)
    full, _ = workspace.resolve(uid, f"attachments/chat-{chat_id}/huge.bin")
    assert not os.path.exists(full) and not os.path.exists(full + ".part")


def test_limits_route(env):
    client, uid, chat_id = env
    data = client.get("/api/agent/attachments/limits").get_json()
    assert data["max_upload_bytes"] == workspace.MAX_UPLOAD_BYTES and data["max_attachments"] == 10


# -- a message with attachments -------------------------------------------------------------------------
def test_message_with_image_pdf_and_text(env, monkeypatch):
    client, uid, chat_id = env
    seen = _capture(monkeypatch)
    for name, data in (("cell.png", PNG_1PX), ("paper.pdf", PDF_MIN), ("seq.fasta", b">p\nMKFLIL\n")):
        assert _upload(client, chat_id, name, data).status_code == 200
    folder = f"attachments/chat-{chat_id}/"
    response = client.post(f"/api/agent/chats/{chat_id}/messages", json={
        "message": "", "context": {},
        "attachments": [{"path": folder + "cell.png"}, folder + "paper.pdf", folder + "seq.fasta"]})
    assert response.status_code == 200
    response.get_data()
    assert _wait(lambda: seen and not router._ACTIVE)
    user = [m for m in seen[0] if m.get("role") == "user"][-1]
    kinds = [p["kind"] for p in user["_attachments"]]
    assert kinds == ["image", "pdf"]
    assert user["_attachments"][1]["media_type"] == "application/pdf"
    assert "MKFLIL" in user["content"] and "attached" in user["content"]
    stored = [m for m in client.get(f"/api/agent/chats/{chat_id}").get_json()["messages"] if m["role"] == "user"]
    text, items = attachments.parse_block(stored[-1]["content"])
    assert text.startswith("Please look at the attached files")
    assert [i["path"] for i in items] == [folder + "cell.png", folder + "paper.pdf", folder + "seq.fasta"]


def test_vision_off_sends_text_only(env, monkeypatch):
    client, uid, chat_id = env
    seen = _capture(monkeypatch)
    assert client.put("/api/agent/settings", json={"vision": "off"}).status_code == 200
    assert _upload(client, chat_id, "cell.png", PNG_1PX).status_code == 200
    response = client.post(f"/api/agent/chats/{chat_id}/messages", json={
        "message": "what is this", "context": {}, "attachments": [f"attachments/chat-{chat_id}/cell.png"]})
    response.get_data()
    assert _wait(lambda: seen and not router._ACTIVE)
    user = [m for m in seen[0] if m.get("role") == "user"][-1]
    assert "_attachments" not in user and "not shown" in user["content"]


def test_missing_attachment_is_reported(env, monkeypatch):
    client, uid, chat_id = env
    seen = _capture(monkeypatch)
    response = client.post(f"/api/agent/chats/{chat_id}/messages", json={
        "message": "hi", "context": {}, "attachments": ["attachments/nope.pdf"]})
    body = response.get_data(as_text=True)
    assert "not in the workspace" in body and not seen
    too_many = client.post(f"/api/agent/chats/{chat_id}/messages", json={
        "message": "hi", "attachments": [f"f{i}.txt" for i in range(11)]})
    assert too_many.status_code == 422


# -- provider formats -----------------------------------------------------------------------------------
def _attached_message():
    return {"role": "user", "content": "look", "_attachment_fallback": "[PDF text]",
            "_attachments": [{"kind": "image", "media_type": "image/png", "data": "QUJD", "name": "a.png"},
                             {"kind": "pdf", "media_type": "application/pdf", "data": "UERG", "name": "b.pdf"}]}


def test_openai_and_responses_formats():
    out = llm._strip_private([_attached_message()])
    parts = out[0]["content"]
    assert parts[0] == {"type": "text", "text": "look"}
    assert parts[1]["image_url"]["url"] == "data:image/png;base64,QUJD"
    assert parts[2] == {"type": "file", "file": {"filename": "b.pdf", "file_data": "data:application/pdf;base64,UERG"}}
    assert not any(k.startswith("_") for k in out[0])
    responses = llm._responses_parts(parts)
    assert [p["type"] for p in responses] == ["input_text", "input_image", "input_file"]


def test_anthropic_format():
    blocks = llm.anthropic_user_blocks(_attached_message())
    assert [b["type"] for b in blocks] == ["image", "document", "text"]
    assert blocks[1]["source"] == {"type": "base64", "media_type": "application/pdf", "data": "UERG"}


def test_refused_media_falls_back_to_text():
    message = _attached_message()
    assert llm.has_images([message])
    stripped = llm.strip_images([message])[0]
    assert "_attachments" not in stripped and stripped["content"].endswith("[PDF text]")
    assert runner._IMAGE_ERROR.search("PDF input is not supported for this model")


# -- Stop ---------------------------------------------------------------------------------------------
def test_stop_ends_a_silent_model_call():
    release = threading.Event()

    def silent():
        release.wait(20)   # a model that has not sent its first token yet
        yield {"type": "text", "text": "late"}

    stop = threading.Event()
    threading.Timer(0.3, stop.set).start()
    started = time.monotonic()
    events = list(runner._until_stopped(silent, stop.is_set, poll_s=0.05))
    release.set()
    assert time.monotonic() - started < 3
    assert events == [{"type": "stopped"}]


def test_until_stopped_passes_events_and_errors():
    def ok():
        yield {"type": "text", "text": "a"}
        yield {"type": "done"}

    assert [e["type"] for e in runner._until_stopped(ok, lambda: False)] == ["text", "done"]

    def broken():
        yield {"type": "text", "text": "a"}
        raise llm.ProviderError("boom", 503)

    with pytest.raises(llm.ProviderError):
        list(runner._until_stopped(broken, lambda: False))


def test_run_wait_does_not_block_under_eventlet(monkeypatch):
    """Under eventlet the SSE wait must poll cooperatively instead of holding the server's only thread."""
    pauses = []
    monkeypatch.setattr(bgruns, "_eventlet_mode", lambda: True)
    monkeypatch.setattr(bgruns, "pause", lambda s: (pauses.append(s), time.sleep(s)))
    run = bgruns.Run(1, 1, None)
    threading.Timer(0.2, lambda: run.push({"type": "delta", "text": "x"})).start()
    batch, done = run.wait(0, timeout=5)
    assert batch == [{"type": "delta", "text": "x"}] and not done and pauses
    assert run.wait(1, timeout=0.1) == ([], False)
