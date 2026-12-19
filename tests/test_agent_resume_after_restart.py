"""A Pandora turn cut off by a server restart is finished quietly (owner 2026-12-18).

Tester 7's chat stopped mid-answer when the server restarted. Now startup recovery resumes the turn: no new
user message is saved, the model gets a "[harness]" note that only it sees, and the user sees the answer finish.
"""
from __future__ import annotations

import os
import time

os.environ.setdefault("ENABLE_COPILOT", "true")

from phonos_app.agent import bgruns, router, runner, store  # noqa: E402
from phonos_app.helpers import startup_recovery  # noqa: E402
from phonos_app.helpers.database import get_db  # noqa: E402
from production.main import app  # noqa: E402
from tests.test_agent_harness import _events, client  # noqa: E402,F401


def _settings(client):
    client.put("/api/agent/settings", json={"base_url": "http://127.0.0.1:11434/v1", "model": "local",
                                            "hindsight_review": "off"})


def _answer(text):
    def gen(**kwargs):
        yield {"type": "text", "text": text}
        yield {"type": "done", "content": text, "reasoning": "", "tool_calls": [], "usage": {}, "finish_reason": "stop"}
    return gen


def _wait_run(chat_id, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        run = bgruns.get(chat_id)
        if run is not None and run.done:
            return run
        time.sleep(0.05)
    raise AssertionError("resumed run did not finish")


def test_resume_saves_no_user_message_and_hides_the_note(client, monkeypatch):
    _settings(client)
    monkeypatch.setattr(runner, "stream_completion", _answer("First half of the answer"))
    chat_id = client.post("/api/agent/chats", json={}).get_json()["chat"]["id"]
    _events(client.post(f"/api/agent/chats/{chat_id}/messages", json={"message": "explain folding"})
            .get_data(as_text=True))

    seen = []

    def second(**kwargs):
        seen.append([dict(m) for m in kwargs["messages"]])
        yield from _answer("second half.")(**kwargs)

    monkeypatch.setattr(runner, "stream_completion", second)
    with app.app_context():
        uid = get_db().execute("SELECT id FROM users WHERE username = 'hadmin'").fetchone()["id"]
    assert router.resume_turn(app, chat_id, uid) is True
    run = _wait_run(chat_id)
    assert run.status == "done"

    # the model saw the history plus the hidden note, last
    assert seen and seen[0][-1] == {"role": "user", "content": runner.RESUME_NOTE}
    assert seen[0][-2]["role"] == "assistant" and "First half" in seen[0][-2]["content"]
    with app.app_context():
        rows = get_db().execute("SELECT role, content FROM phonos_agent_messages WHERE chat_id = %s ORDER BY id",
                                (chat_id,)).fetchall()
    roles = [r["role"] for r in rows]
    assert roles.count("user") == 1  # no new user message
    assert not any("[harness]" in (r["content"] or "") for r in rows)  # the note is never stored or shown
    assert rows[-1]["role"] == "assistant" and rows[-1]["content"] == "second half."


def test_resume_without_user_message_does_nothing(client):
    _settings(client)
    chat_id = client.post("/api/agent/chats", json={}).get_json()["chat"]["id"]
    with app.app_context():
        uid = get_db().execute("SELECT id FROM users WHERE username = 'hadmin'").fetchone()["id"]
        assert store.last_user_message(get_db(), chat_id) is None
    assert router.resume_turn(app, chat_id, uid) is False


def _run(chat_id, uid, status="running", error=None):
    from phonos_app.agent.db import ensure_schema

    db = get_db()
    ensure_schema(db)
    cur = db.execute("INSERT INTO phonos_agent_runs (chat_id, user_id, status, prompt, error) "
                     "VALUES (%s, %s, %s, 'go', %s)", (chat_id, uid, status, error))
    db.commit()
    return cur.lastrowid


def test_recovery_schedules_resume_but_stops_a_restart_loop(client, monkeypatch):
    scheduled = []
    monkeypatch.setattr(startup_recovery, "_schedule_resumes", lambda app_, items: scheduled.extend(items))
    with app.app_context():
        uid = get_db().execute("SELECT id FROM users WHERE username = 'hadmin'").fetchone()["id"]
        _run(5, uid)  # cut off once: resumed
        for _ in range(startup_recovery.MAX_RESUMES):  # chat 6 was already resumed and cut off again and again
            _run(6, uid, "interrupted", startup_recovery.RUN_MESSAGE)
        _run(6, uid)
    startup_recovery.recover_agent_runs(app)
    assert scheduled == [(5, uid)]


def test_resumed_turn_knows_the_server_address_for_the_shell(monkeypatch):
    # Chat 79 (2026-12-18): the resumed turn had no request, so run_code failed with
    # "The server address for the shell is unknown".
    from phonos_app.helpers import shell_container

    monkeypatch.delenv("PHONOS_SHELL_URL", raising=False)
    monkeypatch.setenv("PHONOS_PORT_EFFECTIVE", "5041")
    assert shell_container.own_url().endswith("://127.0.0.1:5041")
    monkeypatch.delenv("PHONOS_PORT_EFFECTIVE")
    assert shell_container.own_url() == ""
    monkeypatch.setenv("PHONOS_SHELL_URL", "http://127.0.0.1:9/")
    assert shell_container.own_url() == "http://127.0.0.1:9"


def test_resume_note_distinguishes_reads_from_uncertain_writes():
    assert "Retry safe reads only" in runner.RESUME_NOTE
    assert "Never repeat an uncertain write" in runner.RESUME_NOTE


def test_structures_may_exceed_the_text_artifact_limit():
    # Boltz-2 XYS-DNA complex (2026-12-18): a 1.0 MB mmCIF was refused as "larger than 512 KB".
    from phonos_app.agent import artifacts

    big = "data_model\n" + "ATOM " * 250_000  # ~1.2 MB
    assert artifacts._content(big, "cif") == big
    assert artifacts._content(big, "pdb") == big
    try:
        artifacts._content(big, "markdown")
    except artifacts.ArtifactError as exc:
        assert "512 KB" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("text artifacts keep the 512 KB limit")
    try:
        artifacts._content("x" * (artifacts.MAX_STRUCTURE + 1), "cif")
    except artifacts.ArtifactError:
        pass
    else:  # pragma: no cover
        raise AssertionError("structures have an upper limit too")


def test_campaign_wake_is_stored_as_a_system_message(client, monkeypatch):
    # The wake-up text ("[campaign wake: ...]") showed in the chat as if the tester had written it.
    from phonos_app.agent import msgqueue

    _settings(client)
    monkeypatch.setattr(runner, "stream_completion", _answer("Chai-1 failed; retrying."))
    chat_id = client.post("/api/agent/chats", json={}).get_json()["chat"]["id"]
    with app.app_context():
        db = get_db()
        uid = db.execute("SELECT id FROM users WHERE username = 'hadmin'").fetchone()["id"]
        msgqueue.add(db, chat_id, uid, "[campaign wake: camp_1 — demo]\nJob outcomes:", context={},
                     extras={"campaign_wake": "camp_1"}, priority=2)
        db.commit()
    assert router._kick(app, chat_id) is True
    _wait_run(chat_id)
    with app.app_context():
        row = get_db().execute("SELECT role, name, content FROM phonos_agent_messages WHERE chat_id = %s "
                               "AND role = 'user'", (chat_id,)).fetchone()
        title = get_db().execute("SELECT title FROM phonos_agent_chats WHERE id = %s", (chat_id,)).fetchone()["title"]
    assert row["name"] == runner.SYSTEM_SENDER and row["content"].startswith("[campaign wake")
    assert "campaign wake" not in (title or "")  # a system message never names the chat
    payload = client.get(f"/api/agent/chats/{chat_id}").get_json()
    msgs = payload.get("messages") or (payload.get("chat") or {}).get("messages") or []
    assert any(m.get("role") == "user" and m.get("name") == "system" for m in msgs)


def test_large_structures_are_read_whole(tmp_path):
    # A 1 MB Boltz-2 complex was cut at 144 KB: one half chain, or "list index out of range" (2026-12-18).
    from phonos_app.agent import bio_tools

    assert bio_tools.MAX_STRUCTURE_TEXT >= 8 * 1024 * 1024
    big = "ATOM" + "x" * 400_000
    text, _ = bio_tools._structure_text(None, {"structure": big})
    assert len(text) == len(big)


def test_recovery_skips_obsolete_run_and_uncommitted_queue_input(client, monkeypatch):
    from phonos_app.agent import msgqueue

    scheduled = []
    monkeypatch.setattr(startup_recovery, "_schedule_resumes", lambda app_, items: scheduled.extend(items))
    with app.app_context():
        db = get_db()
        uid = db.execute("SELECT id FROM users WHERE username = 'hadmin'").fetchone()["id"]
        _run(5, uid)
        _run(5, uid, "done")
        _run(6, uid)
        msgqueue.add(db, 6, uid, "go")
    startup_recovery.recover_agent_runs(app)
    assert scheduled == []
    with app.app_context():
        assert msgqueue.peek_next(get_db(), 6)["prompt"] == "go"


def test_run_receipts_controls_and_chat_escalation_limit(client):
    from phonos_app.agent import runlog
    _settings(client)
    chat_id = client.post("/api/agent/chats", json={}).get_json()["chat"]["id"]
    path = f"/api/agent/chats/{chat_id}"
    assert client.put(path + "/prefs", json={"frontier_calls": 0}).get_json()["prefs"]["frontier_calls"] == "0"
    assert client.put(path + "/prefs", json={"frontier_calls": 21}).status_code == 422
    with app.app_context():
        db = get_db()
        uid = db.execute("SELECT id FROM users WHERE username = 'hadmin'").fetchone()["id"]
        rid = _run(chat_id, uid)
        action, prior = runlog.start(db, rid, 10, 1, "save", "private-args", True)
        assert action and prior is None
        assert runlog.start(db, rid, 10, 2, "save", "private-args", True)[1]["state"] == "running"
        assert runlog.start(db, rid, 11, 1, "save", "private-args", True)[0]
        runlog.boundary(db, rid, 2, {"tool_calls": 2, "secret": 99}, 1.5, 15)
    data = client.get(path + "/runs").get_json()
    assert data["run"]["stats"]["steps"] == 2 and "secret" not in data["run"]["stats"]
    assert len(data["actions"]) == 2 and "private-args" not in str(data)
    for action in ("pause", "resume", "stop"):
        assert client.post(f"{path}/runs/{rid}/control", json={"action": action}).status_code == 200
    assert client.post(f"{path}/runs/{rid}/control", json={"action": "resume"}).status_code == 409
