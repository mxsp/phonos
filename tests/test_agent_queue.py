"""Messages sent while a Copilot answer is running are queued, not refused, and run in order."""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time

import pytest

os.environ.setdefault("ENABLE_COPILOT", "true")

from production.database import init_db  # noqa: E402
from production.main import app  # noqa: E402
from phonos_app.helpers.database import get_db  # noqa: E402
from phonos_app.agent import bgruns, locks, msgqueue, router, runner  # noqa: E402


@pytest.fixture()
def env(monkeypatch, tmp_path, isolated_chat_warmup):
    monkeypatch.setitem(app.config, "ENABLE_COPILOT_ENV", True)
    monkeypatch.setenv("PHONOS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(locks, "redis_client", lambda: None)  # in-process locks: never touch a live Redis
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    app.config.update(TESTING=True, DATABASE_FILE=path, DATABASE_URL="sqlite:///" + path)
    from phonos_app.agent import db as agent_db

    agent_db._READY.clear()
    with app.app_context():
        init_db()
        db = get_db()
        db.execute("INSERT INTO users (user_id, username, plan, credits, is_admin, storage_quota, storage_used) "
                   "VALUES (%s, %s, %s, %s, %s, %s, %s)", ("qadmin", "qadmin", "free", 100, 1, 10_000_000, 0))
        db.commit()
        uid = db.execute("SELECT id FROM users WHERE username = 'qadmin'").fetchone()["id"]
    client = app.test_client()
    with client.session_transaction() as session:
        session["user_id"] = uid
        session["username"] = "qadmin"
        session["is_admin"] = True
    assert client.put("/api/agent/settings", json={"base_url": "http://127.0.0.1:11434/v1", "model": "local",
                                                   "web_enabled": False, "max_steps": 5}).status_code == 200
    chat_id = client.post("/api/agent/chats", json={}).get_json()["chat"]["id"]
    yield client, uid, chat_id
    # let every run finish before the database goes away
    deadline = time.time() + 10
    while time.time() < deadline and (router._ACTIVE or any(not r.done for r in list(bgruns._RUNS.values()))):
        time.sleep(0.05)
    router._ACTIVE.clear()
    bgruns._RUNS.clear()
    try:
        os.unlink(path)
    except OSError:
        pass


def _scripted(monkeypatch, gates: dict[str, threading.Event] | None = None):
    """A model that answers ``answer to <prompt>``; a prompt with a gate waits for it, yielding so Stop works."""
    seen: list[str] = []

    def fake_stream(**kwargs):
        messages = kwargs.get("messages") or []
        prompt = next(m["content"] for m in reversed(messages) if m.get("role") == "user")
        seen.append(prompt)
        gate = (gates or {}).get(prompt)
        if gate is not None:
            deadline = time.time() + 15
            while not gate.is_set() and time.time() < deadline:
                time.sleep(0.03)
                yield {"type": "text", "text": ""}  # gives the runner a chance to see a Stop
        yield {"type": "text", "text": "answer to " + prompt}
        yield {"type": "done", "tool_calls": [], "usage": {}}

    monkeypatch.setattr(runner, "stream_completion", fake_stream)
    return seen


def _wait(condition, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if condition():
            return True
        time.sleep(0.03)
    return False


def _send(client, chat_id, text, **extra):
    return client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": text, "context": {}, **extra})


def _user_messages(client, chat_id):
    data = client.get(f"/api/agent/chats/{chat_id}").get_json()
    return [m["content"] for m in data["messages"] if m["role"] == "user"]


def test_message_during_a_run_is_queued_and_runs_next(env, monkeypatch):
    client, uid, chat_id = env
    gates = {"first": threading.Event()}
    seen = _scripted(monkeypatch, gates)
    _send(client, chat_id, "first")
    assert _wait(lambda: seen == ["first"])
    queued = _send(client, chat_id, "second")
    assert queued.status_code == 202 and queued.get_json()["status"] == "queued"
    third = _send(client, chat_id, "third").get_json()
    assert [q["text"] for q in third["queue"]] == ["second", "third"]
    listing = client.get(f"/api/agent/chats/{chat_id}/queue").get_json()
    assert [q["text"] for q in listing["queue"]] == ["second", "third"] and listing["running"] is True
    # a queued message can be taken back
    assert client.delete(f"/api/agent/chats/{chat_id}/queue/{third['queue'][1]['id']}").get_json()["queue"][0]["text"] == "second"
    gates["first"].set()
    assert _wait(lambda: seen == ["first", "second"] and not router._ACTIVE)
    assert _wait(lambda: _user_messages(client, chat_id) == ["first", "second"])
    assert client.get(f"/api/agent/chats/{chat_id}/queue").get_json()["queue"] == []
    answers = [m["content"] for m in client.get(f"/api/agent/chats/{chat_id}").get_json()["messages"]
               if m["role"] == "assistant"]
    assert answers == ["answer to first", "answer to second"]


def test_send_now_stops_the_running_turn_and_goes_first(env, monkeypatch):
    client, uid, chat_id = env
    gates = {"first": threading.Event()}
    seen = _scripted(monkeypatch, gates)
    _send(client, chat_id, "first")
    assert _wait(lambda: seen == ["first"])
    _send(client, chat_id, "second")
    third = _send(client, chat_id, "third").get_json()
    third_id = third["queue"][1]["id"]
    now = client.post(f"/api/agent/chats/{chat_id}/queue/{third_id}/now").get_json()
    assert [q["text"] for q in now["queue"]] == ["third", "second"]
    assert _wait(lambda: seen == ["first", "third", "second"] and not router._ACTIVE)
    assert _wait(lambda: _user_messages(client, chat_id) == ["first", "third", "second"])


def test_interrupt_flag_queues_in_front_and_stops_the_turn(env, monkeypatch):
    client, uid, chat_id = env
    gates = {"first": threading.Event()}
    seen = _scripted(monkeypatch, gates)
    _send(client, chat_id, "first")
    assert _wait(lambda: seen == ["first"])
    _send(client, chat_id, "later")
    assert _send(client, chat_id, "urgent", interrupt=True).status_code == 202
    assert _wait(lambda: seen == ["first", "urgent", "later"] and not router._ACTIVE)


def test_stop_only_stops_a_running_turn(env, monkeypatch):
    client, uid, chat_id = env
    seen = _scripted(monkeypatch)
    # nothing runs: a Stop must not leave a flag that ends the next turn at once
    assert client.post(f"/api/agent/chats/{chat_id}/cancel", json={}).get_json()["cancelled"] is False
    response = _send(client, chat_id, "hello")
    assert response.status_code == 200
    assert _wait(lambda: seen == ["hello"] and not router._ACTIVE)
    assert _wait(lambda: "answer to hello" in [m["content"] for m in client.get(
        f"/api/agent/chats/{chat_id}").get_json()["messages"] if m["role"] == "assistant"])


def test_queue_is_limited(env, monkeypatch):
    client, uid, chat_id = env
    gates = {"first": threading.Event()}
    seen = _scripted(monkeypatch, gates)
    _send(client, chat_id, "first")
    assert _wait(lambda: seen == ["first"])
    for index in range(msgqueue.MAX_QUEUED):
        assert _send(client, chat_id, f"m{index}").status_code == 202
    overflow = _send(client, chat_id, "one too many")
    assert overflow.status_code == 429 and "waiting" in overflow.get_json()["message"]
    assert client.delete(f"/api/agent/chats/{chat_id}/queue").get_json()["removed"] == msgqueue.MAX_QUEUED
    gates["first"].set()
    assert _wait(lambda: not router._ACTIVE)
    assert seen == ["first"]


def test_orphaned_queue_is_started_when_the_chat_is_opened(env, monkeypatch):
    """Messages left in the queue by a run that died (server restart) start when the page asks for the run."""
    client, uid, chat_id = env
    seen = _scripted(monkeypatch)
    with app.app_context():
        msgqueue.add(get_db(), chat_id, uid, "left behind", {}, {})
    state = client.get(f"/api/agent/chats/{chat_id}/run").get_json()
    assert state["queued_count"] == 1
    assert _wait(lambda: seen == ["left behind"] and not router._ACTIVE)
    assert _wait(lambda: _user_messages(client, chat_id) == ["left behind"])
    assert client.get(f"/api/agent/chats/{chat_id}/run").get_json()["queued_count"] == 0


def test_queue_module_orders_by_priority_then_arrival():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    app.config.update(TESTING=True, DATABASE_FILE=path, DATABASE_URL="sqlite:///" + path)
    from phonos_app.agent import db as agent_db

    agent_db._READY.clear()
    try:
        with app.app_context():
            init_db()
            db = get_db()
            a = msgqueue.add(db, 7, 1, "a")
            b = msgqueue.add(db, 7, 1, "b")
            c = msgqueue.add(db, 7, 1, "c")
            assert [i["text"] for i in msgqueue.listing(db, 7)] == ["a", "b", "c"]
            assert msgqueue.prioritise(db, 7, 1, c["id"]) and not msgqueue.prioritise(db, 7, 2, a["id"])
            assert msgqueue.pop_next(db, 7)["prompt"] == "c"
            assert msgqueue.remove(db, 7, 1, a["id"]) and not msgqueue.remove(db, 7, 1, a["id"])
            assert msgqueue.pop_next(db, 7)["prompt"] == "b" and msgqueue.pop_next(db, 7) is None
            assert msgqueue.listing(db, 8) == []
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def test_worker_start_failure_retains_queue_and_releases_chat(env, monkeypatch):
    client, uid, chat_id = env
    with app.app_context():
        item = msgqueue.add(get_db(), chat_id, uid, "keep this", priority=1)

    def fail_start(self):
        raise RuntimeError("thread unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(bgruns.threading.Thread, "start", fail_start)
        assert router._kick_once(app, chat_id) is None
        assert chat_id not in router._ACTIVE
        run = bgruns.get(chat_id)
        assert run.done and run.status == "error"
        with app.app_context():
            assert msgqueue.peek_next(get_db(), chat_id) == item
    seen = _scripted(monkeypatch)
    assert router._kick_once(app, chat_id)
    assert _wait(lambda: seen == ["keep this"] and not router._ACTIVE)
    assert _user_messages(client, chat_id) == ["keep this"]


def test_failed_message_insert_rolls_back_dequeue(env, monkeypatch):
    _, uid, chat_id = env
    with app.app_context():
        item = msgqueue.add(get_db(), chat_id, uid, "rollback")
    calls = []

    def fail_insert(*args, **kwargs):
        calls.append(1)
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(runner.store, "add_message", fail_insert)
    assert router._kick_once(app, chat_id)
    assert _wait(lambda: bgruns.get(chat_id).done)
    with app.app_context():
        assert msgqueue.peek_next(get_db(), chat_id) == item
    assert calls == [1]


def test_removed_item_cannot_be_consumed_twice(env):
    _, uid, chat_id = env
    with app.app_context():
        db = get_db()
        item = msgqueue.add(db, chat_id, uid, "one")
        assert not msgqueue.take(db, chat_id, uid + 1, item["id"])
        assert msgqueue.take(db, chat_id, uid, item["id"])
        db.commit()
        assert not msgqueue.take(db, chat_id, uid, item["id"])
