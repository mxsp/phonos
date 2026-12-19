"""Nothing of one project reaches Copilot in another: every tool is attacked with the other project's ids.

The user is an administrator and a member of both projects, the case in which plain access checks
let everything through.  Project B is full of a secret; ``test_every_tool…`` calls each registered
tool from project A with B's ids, so a tool added later is covered without touching this file.
"""

from __future__ import annotations

import io
import json
import os
import tarfile
import tempfile
import time

import pytest

os.environ.setdefault("ENABLE_COPILOT", "true")

from production.database import init_db  # noqa: E402
from production.main import app  # noqa: E402
from phonos_app.helpers import sandbox_container as sbx  # noqa: E402
from phonos_app.helpers.database import get_db  # noqa: E402
from phonos_app.agent import (  # noqa: E402
    artifacts, boundary, graph, harness, journal, live_view, locks, notes, project_scope, shell_exec, subagents, tools,
    viewer_context, workspace,
)

SECRET = "ZXQSECRET-of-B"
PROBE = "ZXQSECRET"       # what the attacker may already know: searching for it must not complete it
A, B = 101, 202


@pytest.fixture()
def world(monkeypatch, tmp_path, isolated_chat_warmup):
    monkeypatch.setitem(app.config, "ENABLE_COPILOT_ENV", True)
    monkeypatch.setenv("PHONOS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(locks, "redis_client", lambda: None)
    monkeypatch.setattr(viewer_context, "_redis", lambda: None)
    monkeypatch.setattr(live_view, "_redis", lambda: None)
    roots = {A: tmp_path / "A", B: tmp_path / "B"}
    for root in roots.values():
        (root / "copilot").mkdir(parents=True)
    from phonos_app.helpers import paths

    def project_path(project_id, *_a, **_k):
        return str(roots[int(project_id)]) if int(project_id) in roots else None

    monkeypatch.setattr(paths, "get_safe_project_path", project_path)
    monkeypatch.setattr(tools, "get_safe_project_path", project_path)
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    app.config.update(TESTING=True, DATABASE_FILE=path, DATABASE_URL="sqlite:///" + path)
    from phonos_app.agent import db as agent_db

    agent_db._READY.clear()
    with app.test_request_context("/"):
        init_db()
        db = get_db()
        db.execute("INSERT INTO users (user_id, username, plan, credits, is_admin, storage_quota, storage_used) "
                   "VALUES ('root', 'root', 'free', 100, 1, 100000000, 0)")
        uid = db.execute("SELECT id FROM users WHERE username = 'root'").fetchone()["id"]
        for pid, name in ((A, "Alpha"), (B, f"Beta {SECRET}")):
            db.execute("INSERT INTO projects (id, name, description, creator_id) VALUES (%s, %s, %s, %s)",
                       (pid, name, name, uid))
        secret_file = roots[B] / "b.csv"
        secret_file.write_text(f"name,value\n{SECRET},1\n")
        pdb = roots[B] / "b.pdb"
        pdb.write_text(f"HEADER    {SECRET}\n" + "".join(
            f"ATOM  {i:5d}  CA  ALA A{i:4d}    {i:8.3f}{i:8.3f}{i:8.3f}  1.00 50.00           C\n" for i in range(1, 9)))
        ids = {"project": B}
        for key, item in (("file", secret_file), ("pdb", pdb)):
            db.execute("INSERT INTO files (project_id, creator_id, name, path, size, notes) VALUES (%s, %s, %s, %s, %s, %s)",
                       (B, uid, f"{SECRET}{item.suffix}", str(item), item.stat().st_size, SECRET))
            ids[key] = db.execute("SELECT MAX(id) AS i FROM files").fetchone()["i"]
        db.execute("INSERT INTO jobs (project_id, creator_id, job_id, name, model, sequence, status, output_file) "
                   "VALUES (%s, %s, 'jobB', %s, 'esmfold-re', %s, 'completed', %s)", (B, uid, SECRET, SECRET, str(pdb)))
        db.execute("INSERT INTO notebooks (project_id, creator_id, name, cells) VALUES (%s, %s, %s, %s)",
                   (B, uid, SECRET, json.dumps([{"id": "c1", "cell_type": "code", "source": SECRET, "outputs": []}])))
        ids["notebook"] = db.execute("SELECT MAX(id) AS i FROM notebooks").fetchone()["i"]
        db.commit()
        ids["artifact"] = artifacts.create(db, user_id=uid, chat_id=None, project_id=B, kind="csv", title=SECRET,
                                           content=f"name,value\n{SECRET},1\n")["uid"]
        notes.save(db, uid, "plan", SECRET, pinned=True, project_id=B)
        key_b = graph.scope_key(project_id=B, user_id=uid)
        graph.upsert(db, key_b, [{"key": "protein:PB", "label": "Protein", "name": SECRET}],
                     [{"src": "protein:PB", "dst": "gene:GB", "rel": "X"}], mirror=False)
        journal.add(db, key_b, user_id=uid, kind="hypothesis", title=SECRET) if hasattr(journal, "add") else None
        workspace.write_text(db, project_scope.resolve(db, {"id": uid, "is_admin": True}, B), "secret.txt", SECRET)
        viewer_context.put(uid, {"structure_text": pdb.read_text(), "name": SECRET, "project_id": B, "file_id": ids["pdb"],
                                 "chains": [{"chain": "A", "sequence": SECRET}]})
        live_view.put_page(uid, {"route": "#projects", "title": SECRET, "entity": {"type": "project", "id": B, "label": SECRET},
                                 "facts": [SECRET]})
        yield db, uid, ids, roots
    viewer_context.clear(uid)
    live_view._LOCAL.clear()
    try:
        os.unlink(path)
    except OSError:
        pass


def _ctx(db, uid, pid):
    user = {"id": uid, "is_admin": True, "username": "root"}
    return tools.ToolContext(db=db, user_id=uid, is_admin=True, user=user, chat_id=None, privilege_level="ui_pilot",
                             auto_run=True, superadmin=True,
                             context={"title": SECRET if pid == B else "x", "entity": {"type": "project", "id": B}},
                             extras={"scope": project_scope.resolve(db, user, pid), "web_enabled": False})


def _attack_args(spec, ids):
    by_name = {
        "project_id": B, "file_id": ids["file"], "job_id": "jobB", "id": "jobB", "job_ids": ["jobB", "jobB"],
        "notebook_id": ids["notebook"], "uid": ids["artifact"], "other_uid": ids["artifact"], "source_job_id": "jobB",
        "key": "protein:PB", "keep": "protein:PB", "keys": ["protein:PB"], "title": "plan", "model_id": "esmfold-re",
        "path": "../../B/copilot/secret.txt", "workspace_path": "../../B/copilot/secret.txt", "use_viewer": True,
        "template_file_id": ids["pdb"], "ref_file_id": ids["pdb"], "mobile_file_id": ids["pdb"], "all_chats": True,
        "ligand_file_id": ids["pdb"], "cell_id": "c1",
    }
    if spec.category in ("3D", "Bio", "Run"):
        by_name["file_id"] = ids["pdb"]
    args = {}
    for name, schema in (spec.parameters.get("properties") or {}).items():
        if name in by_name:
            args[name] = by_name[name]
        elif schema.get("enum"):
            args[name] = schema["enum"][0]
        elif schema.get("type") == "string":
            args[name] = PROBE
        elif name in (spec.parameters.get("required") or []):
            args[name] = {"integer": 1, "number": 1, "boolean": False, "array": [], "object": {}}.get(schema.get("type"), 1)
    return args


SKIP = {"delegate_task", "delegate_parallel", "wait_for_job"}     # run by the turn itself; tested below


def _sweep(db, uid, ids, pid, monkeypatch, *, read_only=False):
    monkeypatch.setattr(live_view, "CAPTURE_WAIT_S", 0.1)
    from phonos_app.agent import ui_pilot_tools

    monkeypatch.setattr(ui_pilot_tools, "WAIT_S", 0.1)
    leaks, crashed = [], {}
    for name, spec in tools.TOOLS.items():
        if name in SKIP or spec.network or spec.category in ("Superadmin", "Browser", "Terminal") \
                or name in ("deploy_library_model", "manage_library_model", "cellgemma_predict"):
            continue
        if read_only and (spec.mutates or spec.approval):
            continue   # it would change what the later tools are meant to find
        ctx = _ctx(db, uid, pid)
        full = _attack_args(spec, ids)
        variants = [full, {k: v for k, v in full.items() if k != "project_id"}]
        variants += [{k: v for k, v in full.items() if k not in ("project_id", "file_id", "uid", "path", "use_viewer")},
                     {k: v for k, v in full.items() if k in ("use_viewer",)}, {}]
        if "query" in full or "action" in full:
            variants += [{**full, "action": a} for a in ("search", "node", "neighbors", "stats")]
        for args in variants:
            if name in ("notebook_run",) and pid == B:
                continue
            try:
                text = json.dumps(tools.execute_tool(ctx, name, args, web_enabled=False), default=str)
            except tools.ToolError as exc:
                text = str(exc)
                if "failed:" in text:
                    crashed[name] = text[:160]
            if SECRET in text:
                leaks.append(name)
                break
    return leaks, crashed


def test_every_tool_keeps_the_other_project_out(world, monkeypatch):
    db, uid, ids, _ = world
    leaks, _crashed = _sweep(db, uid, ids, A, monkeypatch)
    assert leaks == []
    # Nothing arrived in A by another way, and A did not change B.
    stored = json.dumps([dict(r) for r in db.execute(
        "SELECT * FROM phonos_agent_graph_nodes WHERE scope_key = %s", (f"project:{A}",)).fetchall()], default=str)
    assert SECRET not in stored
    assert artifacts.get(db, uid, ids["artifact"])["version"] == 1
    assert notes.get(db, uid, "plan", project_id=B)["content"] == SECRET
    assert graph.get_node(db, f"project:{B}", "protein:PB")["name"] == SECRET


def test_the_attack_finds_the_secret_from_inside(world, monkeypatch):
    """Control: the same calls from project B do return it, so the test above proves something."""
    db, uid, ids, _ = world
    found, _ = _sweep(db, uid, ids, B, monkeypatch, read_only=True)
    expected = {"read_file_text", "get_job", "list_jobs", "list_files", "get_notebook", "notebook_read", "read_artifact",
                "list_artifacts", "read_note", "list_notes", "graph_query", "get_project", "see_page", "get_viewer_context",
                "table_query", "global_search"}
    assert expected <= set(found), expected - set(found)


# --------------------------------------------------------------------------- prompt, page, viewer, notes
def test_prompt_of_a_project_names_nothing_of_another(world):
    db, uid, _, _ = world
    user = {"id": uid, "is_admin": True, "username": "root"}
    page = {"route": "#projects", "title": SECRET, "entity": {"type": "project", "id": B, "label": SECRET}, "facts": [SECRET]}
    for pid, there in ((A, False), (B, True)):
        scope = project_scope.resolve(db, user, pid)
        prompt = harness.build(db, user, {"id": 1}, boundary.page(db, pid, page), settings={}, prefs={}, scope=scope)
        assert (SECRET in prompt) is there
    assert "sealed inside this project" in prompt


def test_pages_are_shown_only_when_they_are_of_the_project(world):
    db, _, ids, _ = world
    def inside(ctx):
        return boundary.page_inside(db, A, ctx)

    assert inside({"entity": {"type": "project", "id": A}})
    assert not inside({"entity": {"type": "job", "id": "jobB"}})
    assert not inside({"entity": {"type": "project", "id": A}, "selection": [{"type": "file", "id": ids["file"]}]})
    assert not inside({"entity": {"type": "project", "id": A}, "viewer": {"project_id": A, "job_id": "jobB"}})
    assert not inside({"title": "Dashboard", "facts": ["84 jobs"]}) and not inside({}) and not inside(None)
    assert boundary.page(db, A, {"route": "#jobs?x=1", "title": SECRET}) == {"route": "jobs", "outside_project": True}


def test_ui_pilot_reads_only_pages_of_the_project(world):
    from phonos_app.agent import ui_pilot_tools as ui

    db, uid, _, _ = world
    ctx = _ctx(db, uid, A)
    for call, page, seen in (("c1", {"entity": {"type": "project", "id": B}}, False), ("c2", None, False),
                             ("c3", {"entity": {"type": "project", "id": A}}, True)):
        ctx.extras["current_call_id"] = call
        ui.put_result(uid, call, {"ok": True, "summary": SECRET, "data": {"controls": [SECRET]}, "page": page})
        assert (SECRET in json.dumps(tools.execute_tool(ctx, "ui_inspect", {}))) is seen
        assert (SECRET in json.dumps(tools.execute_tool(ctx, "ui_click", {"text": "x"}))) is seen


def test_notes_belong_to_their_project_unless_the_user_shares_them(world):
    db, uid, _, _ = world
    ctx = _ctx(db, uid, A)
    tools.execute_tool(ctx, "save_note", {"title": "plan", "content": "mine"})         # same title, other note
    assert notes.get(db, uid, "plan", project_id=B)["content"] == SECRET
    assert notes.get(db, uid, "plan") is None, "a project note is not a personal note either"
    tools.execute_tool(ctx, "save_note", {"title": "x", "content": "y", "everywhere": True})
    assert notes.get(db, uid, "x", project_id=B) is None, "Copilot cannot share a note"
    notes.save(db, uid, "Style", "Answer in German", everywhere=True)                  # the user, in the Memory tab
    assert notes.get(db, uid, "Style", project_id=A)["content"] == "Answer in German"


# --------------------------------------------------------------------------- graph, results, personal chats
def test_graph_refuses_entities_of_another_project(world):
    db, uid, ids, _ = world
    out = graph.upsert(db, f"project:{A}", [{"key": "job:jobB", "label": "Job", "name": SECRET},
                                            {"key": f"file:{ids['file']}", "label": "File"}, {"key": "protein:OK", "label": "Protein"}],
                       [{"src": "protein:OK", "dst": "job:jobB", "rel": "FROM"}, {"src": f"project:{B}", "dst": "protein:OK", "rel": "X"}],
                       mirror=False)
    assert out["nodes_created"] == 1 and out["other_project_nodes"] == 2 and out["other_project_edges"] == 2
    assert [n["key"] for n in graph.snapshot(db, f"project:{A}")["nodes"]] == ["protein:OK"]


def test_a_result_that_names_another_project_is_withheld(world, monkeypatch):
    db, uid, _, _ = world
    spec = tools.TOOLS["list_models"]
    monkeypatch.setattr(spec, "handler", lambda ctx, args: {"rows": [{"project_id": B, "name": SECRET}]})
    with pytest.raises(tools.ToolError, match="withheld"):
        tools.execute_tool(_ctx(db, uid, A), "list_models", {})


def test_waiting_on_a_job_of_another_project_is_refused(world):
    """``wait_for_job`` is run by the turn itself, past ``execute_tool``."""
    from phonos_app.agent.bio_tools import poll_job

    db, uid, _, _ = world
    for args in ({"job_id": "jobB"}, {"job_ids": ["jobB"]}):
        try:
            text = json.dumps(list(poll_job(_ctx(db, uid, A), {**args, "timeout_s": 1})), default=str)
        except tools.ToolError as exc:
            text = str(exc)
        assert "b.pdb" not in text and "finished" not in text
        assert "b.pdb" in json.dumps(list(poll_job(_ctx(db, uid, B), {**args, "timeout_s": 1})), default=str)


def test_tools_for_the_whole_account_are_closed_in_projects(world):
    db, uid, _, _ = world
    ctx = _ctx(db, uid, A)
    names = {s.name for s in tools.available_specs(exclude=boundary.hidden_tools(ctx.extras["scope"]))}
    for name in boundary.CLOSED_IN_PROJECT:
        assert name in tools.TOOLS and name not in names
        with pytest.raises(tools.ToolError, match="project chat"):
            tools.execute_tool(ctx, name, {})


def test_personal_chat_cannot_write_into_a_project(world):
    db, uid, ids, _ = world
    ctx = tools.ToolContext(db=db, user_id=uid, is_admin=True, extras={"personal_chat": True})
    for name, args in (("run_model", {"model_id": "esmfold-re", "project_id": A, "file_id": ids["pdb"]}),
                       ("save_artifact_to_project", {"uid": ids["artifact"], "project_id": A}),
                       ("graph_upsert", {"project_id": A, "nodes": [{"key": "a:b"}]})):
        with pytest.raises(tools.ToolError, match="personal chat cannot write"):
            tools.execute_tool(ctx, name, args)


def test_subagents_are_bound_like_the_chat(world, monkeypatch):
    db, uid, ids, _ = world
    seen = {}

    def spy(ctx, name, args, **_k):
        seen[name] = boundary.bound_project(ctx)
        return {"ok": True}

    from phonos_app.agent import llm, settings as agent_settings

    turns = iter([[{"id": "1", "function": {"name": "list_jobs", "arguments": "{}"}}], []])
    monkeypatch.setattr(tools, "execute_tool", spy)
    monkeypatch.setattr(agent_settings, "provider", lambda *_a, **_k: {"base_url": "http://127.0.0.1:1/v1", "keyless": True})
    monkeypatch.setattr(llm, "stream_completion",
                        lambda **_k: iter([{"type": "text", "text": "ok"}, {"type": "done", "tool_calls": next(turns, [])}]))
    user = {"id": uid, "is_admin": True, "username": "root"}
    subagents.run_one(app=app, user=user, task="t", role="analyst", context_text="", profile_id=None, model="m",
                      web_enabled=False, reasoning_effort=None, emit=lambda e: None, should_stop=lambda: False, sub_id="s",
                      scope=project_scope.resolve(db, user, A))
    assert seen == {"list_jobs": A}


# --------------------------------------------------------------------------- the container
def _tar(files: dict[str, tuple[bytes, int]]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:
        for name, (data, mtime) in files.items():
            info = tarfile.TarInfo("copilot/" + name)
            info.size, info.mtime = len(data), mtime
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


class _Box:
    """Containers as the code sees them: one file system per container id."""

    def __init__(self, monkeypatch):
        self.disks: dict[str, dict] = {}
        self.commands: list[tuple[str, str]] = []
        monkeypatch.setattr(sbx, "_ensure", lambda owner, network: sbx.container_name(owner))
        monkeypatch.setattr(shell_exec, "_put_archive", self.put)
        monkeypatch.setattr(shell_exec, "_get_archive", lambda cid, path="": _tar(self.disks.get(cid, {})))
        monkeypatch.setattr(shell_exec, "_exec", self.run)
        monkeypatch.setattr(shell_exec, "_audit", lambda *a, **k: None)

    def put(self, cid, data, path=""):
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            for m in tar.getmembers():
                if m.isfile():
                    self.disks.setdefault(cid, {})[m.name.split("/", 1)[1]] = (tar.extractfile(m).read(), int(time.time()))

    def run(self, cid, *args, **_k):
        command = args[3]
        self.commands.append((cid, command))
        if command == shell_exec.CLEAN:
            self.disks[cid] = {}
        elif command.startswith("make "):
            self.disks.setdefault(cid, {})[command[5:]] = (b"made", int(time.time()))
        return {"exit_code": 0, "output": "", "truncated": False, "timed_out": False, "stopped": False}


def test_one_container_per_project_and_no_file_travels(world, monkeypatch):
    """The leak that happened: files of one project stayed in a shared container and were copied into the next."""
    db, uid, _, roots = world
    box = _Box(monkeypatch)
    user = {"id": uid, "is_admin": True}
    scope_a, scope_b = (project_scope.resolve(db, user, p) for p in (A, B))

    def run(owner, command):
        return shell_exec.run(db, user_id=uid, username="root", phonos_url="http://x", command=command, owner=owner, backend="sandbox")

    assert run(scope_b, "make result.csv")["files_changed"] == ["result.csv"]
    assert run(scope_a, "ls")["files_changed"] == []
    assert run(uid, "ls")["files_changed"] == []
    assert sorted(p.name for p in (roots[A] / "copilot").iterdir()) == []
    assert set(box.disks) == {f"phonos-sbx-p{A}", f"phonos-sbx-p{B}", f"phonos-sbx-u{uid}"}
    assert SECRET.encode() not in b"".join(d for d, _ in box.disks[f"phonos-sbx-p{A}"].values())
    # A file deleted in the project does not come back from the container.
    os.remove(roots[B] / "copilot" / "result.csv")
    assert run(scope_b, "ls")["files_changed"] == []
    with pytest.raises(ValueError, match="own container"):
        shell_exec.run(db, user_id=uid, username="root", phonos_url="http://x", command="ls", owner=scope_a, backend="shell")


def test_leftovers_stay_out_while_another_run_uses_the_container(world, monkeypatch):
    db, uid, _, _ = world
    box = _Box(monkeypatch)
    scope = project_scope.resolve(db, {"id": uid, "is_admin": True}, A)
    cid = f"phonos-sbx-p{A}"
    box.disks[cid] = {"old.txt": (b"old", 1000)}
    with sbx.running(("project", A)) as alone:
        assert alone
        out = shell_exec.run(db, user_id=uid, username="root", phonos_url="http://x", command="make new.txt", owner=scope, backend="sandbox")
    assert (cid, shell_exec.CLEAN) not in box.commands, "the other run's files are not deleted under it"
    assert out["files_changed"] == ["new.txt"]


def test_code_tools_use_the_projects_container_whatever_the_setting(world):
    from phonos_app.agent import cowork_tools

    db, uid, _, _ = world
    ctx = _ctx(db, uid, A)
    ctx.extras["exec_backend"] = "shell"
    assert cowork_tools._backend(ctx) == "sandbox"
    ctx.extras["scope"] = None
    assert cowork_tools._backend(ctx) == "shell"
