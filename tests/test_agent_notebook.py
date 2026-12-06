"""Copilot ↔ Notebook IDE (agent/notebook_tools.py, socket_handlers_notebook agent hooks, page context)."""
from __future__ import annotations

import json

import pytest

from phonos_app import socket_handlers_notebook as snb
from phonos_app.agent import notebook_tools as nt
from phonos_app.agent import page_context
from phonos_app.agent.tools import TOOLS, ToolContext, ToolError, pack_of, packs_for_turn

PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="


class FakeDB:
    def __init__(self, notebook, role="Project Contributor", session=None):
        self.notebook, self.role, self.session = dict(notebook), role, session
        self.updates = []

    def execute(self, sql, params=()):
        db = self

        class Result:
            def fetchone(self_inner):
                if "FROM notebooks n" in sql:
                    return dict(db.notebook, project_role=db.role)
                if "FROM notebook_sessions" in sql:
                    return db.session
                return None

        if sql.startswith("UPDATE notebooks"):
            self.updates.append(json.loads(params[0]))
            self.notebook["cells"] = params[0]
        return Result()

    def commit(self):
        pass


def _nb(cells):
    return {"id": 7, "name": "QC", "project_id": 3, "creator_id": 99, "cells": json.dumps(cells),
            "metadata": json.dumps({"kernel": "python3"})}


CELLS = [{"id": "c1", "type": "code", "source": "x = 1", "outputs": []},
         {"id": "c2", "type": "code", "source": "1/0", "outputs": [
             {"output_type": "error", "ename": "ZeroDivisionError", "evalue": "division by zero",
              "traceback": ["\x1b[31mTraceback\x1b[0m", "ZeroDivisionError: division by zero"]}]},
         {"id": "m1", "type": "markdown", "source": "# Notes", "outputs": []}]


def _ctx(db, context=None):
    return ToolContext(db=db, user_id=5, context=context or {"notebook": {"id": 7}},
                       extras={"username": "ana"})


def test_tools_are_registered_in_the_collab_pack_and_preloaded_on_the_notebook_page():
    for name in ("notebook_read", "notebook_edit", "notebook_run"):
        assert pack_of(TOOLS[name]) == "collab"
    assert TOOLS["notebook_edit"].approval and TOOLS["notebook_run"].approval
    assert "collab" in packs_for_turn("fix this", {"route": "notebook", "notebook": {"id": 7}})
    assert "collab" in packs_for_turn("why does the kernel crash?")


def test_outputs_are_compact_and_images_attached():
    shaped, images = nt.shape_outputs([
        {"output_type": "stream", "name": "stdout", "text": "hello\n"},
        {"output_type": "error", "ename": "KeyError", "evalue": "'a'", "traceback": ["\x1b[31mline\x1b[0m"]},
        {"output_type": "display_data", "data": {"image/png": PNG, "text/plain": "<Figure>"}},
    ])
    assert shaped[0] == {"type": "stdout", "text": "hello\n"}
    assert shaped[1]["traceback"] == "line"  # ANSI colours removed
    assert "attached for viewing" in shaped[2]["image"] and images[0]["media_type"] == "image/png"


def test_read_uses_live_outputs_and_reports_errors(monkeypatch):
    db = FakeDB(_nb(CELLS))
    monkeypatch.setattr(nt, "_live_session", lambda ctx, nid: ("tok", "idle"))
    monkeypatch.setattr(snb, "session_outputs", lambda token: {
        "c1": {"outputs": [{"output_type": "stream", "name": "stdout", "text": "live!"}], "status": "ok"}})
    result = nt.notebook_read(_ctx(db), {})
    by_id = {c["id"]: c for c in result["cells"]}
    assert by_id["c1"]["outputs_from"] == "live" and by_id["c1"]["outputs"][0]["text"] == "live!"
    assert by_id["c2"]["outputs_from"] == "saved" and by_id["c2"]["outputs"][0]["ename"] == "ZeroDivisionError"
    assert "outputs" not in by_id["m1"] and "errors in 1 cell" in result["summary"]


def test_notebook_id_never_comes_from_a_project_in_the_view():
    db = FakeDB(_nb(CELLS))
    with pytest.raises(ToolError, match="notebook_id"):
        nt.notebook_read(_ctx(db, {"settings": {"project_id": 3}}), {})


def test_edit_makes_a_restore_point_saves_and_reloads_open_tabs(monkeypatch):
    db = FakeDB(_nb(CELLS))
    snapshots, emitted = [], []
    import phonos_app.helpers.notebook_history as history

    monkeypatch.setattr(history, "create_notebook_snapshot",
                        lambda nid, uid, **kw: snapshots.append((nid, kw["action"])) or {"commit_hash": "abc"})

    class IO:
        def emit(self, event, data, room=None, namespace=None):
            emitted.append((event, room, len(data["cells"])))

    monkeypatch.setitem(snb._AGENT, "socketio", IO())
    result = nt.notebook_edit(_ctx(db), {"message": "fix division", "operations": [
        {"op": "replace", "cell_id": "c2", "source": "1/1"},
        {"op": "insert", "after": "c2", "source": "print('done')"},
        {"op": "delete", "cell_id": "m1"},
        {"op": "move", "cell_id": "c1", "after": "end"}]})
    cells = db.updates[-1]
    assert [c["source"] for c in cells] == ["1/1", "print('done')", "x = 1"]
    assert cells[0]["outputs"] == [] and cells[1]["id"] == result["inserted"][0]
    assert snapshots == [(7, "copilot_edit")] and result["restore_point"] == "abc"
    assert emitted == [("notebook:copilot_edit", "notebook_collab:7", 3)]


def test_viewers_cannot_edit_or_run():
    db = FakeDB(_nb(CELLS), role="Project Viewer")
    with pytest.raises(ToolError, match="not change it"):
        nt.notebook_edit(_ctx(db), {"operations": [{"op": "delete", "cell_id": "c1"}]})
    with pytest.raises(ToolError):
        nt.notebook_run(_ctx(db), {"cell_id": "c1"})


def test_run_needs_a_running_kernel_and_never_starts_one(monkeypatch):
    db = FakeDB(_nb(CELLS), session=None)
    with pytest.raises(ToolError, match="does not start kernels"):
        nt.notebook_run(_ctx(db), {"cell_id": "c1"})


def test_run_dispatches_through_the_ide_path_and_returns_outputs(monkeypatch):
    db = FakeDB(_nb(CELLS))
    monkeypatch.setattr(nt, "_live_session", lambda ctx, nid: ("tok", "idle"))
    calls = []
    monkeypatch.setattr(snb, "agent_execute",
                        lambda user, token, cid, code, kind: calls.append((user["id"], token, cid, code)) or "m1")
    monkeypatch.setattr(snb, "collect_cell_run", lambda token, msg: {
        "done": True, "reply": {"status": "error", "execution_count": 4},
        "outputs": [{"output_type": "error", "ename": "ZeroDivisionError", "evalue": "division by zero",
                     "traceback": []},
                    {"output_type": "display_data", "data": {"image/png": PNG}}]})
    result = nt.notebook_run(_ctx(db), {"cell_id": "c2"})
    assert calls == [(5, "tok", "c2", "1/0")]
    assert result["status"] == "error" and result["ok"] is False and "ZeroDivisionError" in result["error"]
    assert result["_images"][0]["data"] == PNG


def test_socket_buffer_helpers():
    snb._output_buffers["s1"] = [
        {"event": "notebook:output", "data": {"msg_id": "m1", "cell_id": "c1", "output_type": "stream", "text": "a"}},
        {"event": "notebook:output", "data": {"msg_id": "m2", "cell_id": "c2", "output_type": "stream", "text": "b"}},
        {"event": "notebook:execute_reply", "data": {"msg_id": "m1", "cell_id": "c1", "status": "ok"}},
    ]
    try:
        run = snb.collect_cell_run("s1", "m1")
        assert run["done"] and len(run["outputs"]) == 1
        assert snb.collect_cell_run("s1", "m2")["done"] is False
        per_cell = snb.session_outputs("s1")
        assert per_cell["c1"]["status"] == "ok" and per_cell["c2"]["outputs"][0]["text"] == "b"
    finally:
        snb._output_buffers.pop("s1", None)
    with pytest.raises(RuntimeError):
        saved = snb._AGENT.pop("execute", None)
        try:
            snb.agent_execute({"id": 1}, "s", "c", "1")
        finally:
            if saved:
                snb._AGENT["execute"] = saved


def test_page_context_carries_the_notebook():
    clean = page_context.sanitize({"route": "notebook", "notebook": {
        "id": 7, "name": "QC\x00", "cells": 3, "kernel": "idle", "selected_cell": "c2", "selected_index": 1,
        "selected_source": "1/0", "cells_with_errors": ["c2"], "evil": "x"}})
    assert clean["notebook"] == {"id": 7, "cells": 3, "selected_index": 1, "name": "QC", "kernel": "idle",
                                 "selected_cell": "c2", "selected_source": "1/0", "cells_with_errors": ["c2"]}
    text = page_context.render(clean)
    assert "Selected cell: c2 (index 1): 1/0" in text and "Cells showing errors: c2" in text
