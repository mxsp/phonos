"""Operator rules over Pandora (ask first / auto-run per group or tool, levels for users) and the
copilot container lifecycle (deploy on session start, idle removal, image download again)."""

from __future__ import annotations

import json
import time

import pytest

from phonos_app.agent import autonomy, settings as agent_settings, tools
from phonos_app.helpers import container_manager as cm
from phonos_app.helpers import sandbox_container as sbx
from tests.test_phonos_shell import FakeDocker


class _DB:
    def commit(self):
        pass

    def rollback(self):
        pass

    def execute(self, *a, **k):
        class _C:
            def fetchone(self):
                return None

            def fetchall(self):
                return []

        return _C()


def _ctx(level="auto", policy=()):
    return tools.ToolContext(db=_DB(), user_id=7, is_admin=True, privilege_level=level, policy=policy,
                             auto_run=level in ("auto", "ui_pilot"))


def _reason(level, tool, policy=None, args=None):
    settings = {"tool_policy": json.dumps(policy or {})}
    free = autonomy.Autonomy(level, "semi", False, autonomy.policy_pairs(settings))
    return autonomy.approval_reason(free, tools.TOOLS[tool], args or {}, _ctx(level, free.policy))


# --------------------------------------------------------------------------- operator rules
def test_policy_values_are_cleaned():
    raw = {"code": "auto", "web": "ASK", "jobs": "chat", "x;drop": "auto", "notebook_run": "maybe"}
    assert agent_settings.load_tool_policy(raw) == {"code": "auto", "web": "ask"}
    assert agent_settings.load_tool_policy("not json") == {}
    assert agent_settings.load_user_levels(["ask", "ui_pilot", "nonsense"]) == ["ask", "ui_pilot"]


def test_operator_ask_beats_an_auto_chat_and_auto_beats_an_ask_chat():
    assert _reason("auto", "run_python") == ""
    assert "operator" in _reason("auto", "run_python", {"code": "ask"})
    assert _reason("ask", "run_python")  # the chat asks
    assert _reason("ask", "run_python", {"code": "auto"}) == ""


def test_tool_name_beats_its_group():
    policy = {"code": "auto", "run_command": "ask"}
    assert _reason("ask", "run_python", policy) == ""
    assert _reason("ask", "run_command", policy)


def test_page_clicks_can_be_freed_outside_ui_pilot():
    assert _reason("auto", "ui_click", args={"text": "x"})
    assert _reason("auto", "ui_click", {"page": "auto"}, {"text": "x"}) == ""


def test_irreversible_asks_unless_the_operator_frees_it():
    assert _reason("ui_pilot", "graph_delete")
    assert _reason("ui_pilot", "graph_delete", {"server": "auto"})  # "server" does not cover deletes
    assert _reason("ui_pilot", "graph_delete", {"irreversible": "auto"}) == ""


def test_jobs_rule_controls_automatic_submission():
    assert autonomy.may_auto_submit(_ctx("ask", (("jobs", "auto"),)), "x", {}, {}) is True
    assert autonomy.may_auto_submit(_ctx("auto", (("jobs", "ask"),)), "x", {}, {}) is False


def test_user_levels_limit_non_admins_only():
    settings = {"user_levels": json.dumps(["ask", "smart"]), "permission_default": "smart"}
    user = {"id": 2, "is_admin": False}
    admin = {"id": 1, "is_admin": True}
    prefs = {"privilege_level": "ui_pilot", "work_mode": "baller"}
    free = autonomy.resolve(settings, prefs, {}, user)
    assert free.level == "smart" and not free.baller
    assert autonomy.resolve(settings, prefs, {}, admin).level == "ui_pilot"
    # no default allowed either: the safest allowed level
    assert autonomy.resolve({"user_levels": '["ask"]', "permission_default": "auto"},
                            {"privilege_level": "auto"}, {}, user).level == "ask"


def test_tour_ignores_operator_rules():
    free = autonomy.resolve({"tool_policy": '{"code": "auto"}'}, {"tour_mode": "onboarding"}, {}, {"is_admin": True})
    assert free.level == "ask" and free.policy == ()


def test_policy_text_names_the_rules():
    free = autonomy.Autonomy("auto", policy=(("code", "auto"), ("web", "ask")))
    text = autonomy.policy_text(free)
    assert "Code in the sandbox" in text and "always asks first" in text
    assert autonomy.policy_text(autonomy.Autonomy("auto")) == ""


def test_settings_validate_operator_fields(monkeypatch):
    saved = {}

    class _Cur:
        def fetchone(self):
            return None

    class _SaveDB(_DB):
        def execute(self, sql, params=()):
            if sql.startswith("INSERT"):
                saved[params[0]] = params[1]
            return _Cur()

    monkeypatch.setattr(agent_settings, "ensure_schema", lambda db: None)
    monkeypatch.setattr(agent_settings, "public_settings", lambda db: {})
    agent_settings.save_settings(_SaveDB(), 1, {
        "tool_policy": {"code": "auto", "web": "chat"}, "user_levels": ["ask"], "sandbox_deploy": "on_demand",
        "sandbox_idle_minutes": 5, "sandbox_idle_image": "remove", "sandbox_image": "ghcr.io/acme/sbx:1.2"})
    assert json.loads(saved["tool_policy"]) == {"code": "auto"}
    assert saved["user_levels"] == '["ask"]' and saved["sandbox_deploy"] == "on_demand"
    assert saved["sandbox_idle_minutes"] == "5" and saved["sandbox_idle_image"] == "remove"
    for bad in ({"tool_policy": {"code": "yes"}}, {"user_levels": ["root"]}, {"sandbox_deploy": "always"},
                {"sandbox_idle_minutes": 0}, {"sandbox_image": "bad image; rm -rf"}):
        with pytest.raises(agent_settings.SettingsError):
            agent_settings.save_settings(_SaveDB(), 1, bad)


# --------------------------------------------------------------------------- container lifecycle
class LifecycleDocker(FakeDocker):
    """FakeDocker plus container listing, image pulls and image deletes."""

    def __init__(self):
        super().__init__()
        self.pulls = []
        self.deleted_images = []

    def json(self, method, path, params=None, body=None, timeout=None, ok=(200, 201, 204, 304)):
        if path == "/containers/json":
            self.calls.append((method, path, params, body))
            return [{"Id": c["Id"], "Names": ["/" + name], "Created": c.get("Created", int(time.time()))}
                    for name, c in self.containers.items()]
        if path.startswith("/images/") and method == "DELETE":
            self.calls.append((method, path, params, body))
            name = path[len("/images/"):]
            self.images.discard(name)
            self.deleted_images.append(name)
            return None
        return super().json(method, path, params, body, timeout, ok)

    def stream(self, method, path, params=None, data=None, content_type=None, timeout=None, on_line=None):
        if path == "/images/create":
            ref = f"{params['fromImage']}:{params['tag']}"
            self.pulls.append(ref)
            self.images.add(ref)
            return 200
        return super().stream(method, path, params, data, content_type, timeout, on_line)


@pytest.fixture
def docker(monkeypatch):
    fake = LifecycleDocker()
    cm.set_client(fake)
    monkeypatch.setattr(sbx, "_shared", lambda: None)
    monkeypatch.setattr(sbx, "_start_reaper", lambda: None)
    sbx._last_used.clear()
    sbx._warming.clear()
    sbx._building.update({"thread": None, "error": "", "image": ""})
    sbx.configure({})
    yield fake
    cm.set_client(None)
    sbx._last_used.clear()
    sbx.configure({})


def _join_warm():
    for thread in list(sbx._warming.values()):
        thread.join(5)
    if sbx._building.get("thread"):
        sbx._building["thread"].join(5)


def test_configure_clamps_and_defaults():
    cfg = sbx.configure({"sandbox_idle_minutes": "99999", "sandbox_deploy": "nonsense"})
    assert cfg["deploy"] == "session" and cfg["idle_seconds"] == 24 * 3600
    assert sbx.configure({"sandbox_idle_minutes": "abc"})["idle_seconds"] == sbx.IDLE_SECONDS
    sbx.configure({})


def test_session_start_deploys_even_without_code_and_builds_the_missing_image(docker):
    assert sbx.warm(5)["state"] == "deploying"
    _join_warm()
    assert docker.builds == [sbx.image_ref()]
    assert docker.containers["phonos-sbx-u5"]["State"]["Running"]
    assert sbx.warm(5)["state"] == "running"  # a second open just refreshes the idle clock


def test_on_demand_mode_does_not_warm(docker):
    sbx.configure({"sandbox_deploy": "on_demand"})
    assert sbx.warm(5)["state"] == "on_demand"
    assert docker.containers == {} and docker.builds == []


def test_registry_image_is_downloaded_not_built(docker):
    sbx.configure({"sandbox_image": "ghcr.io/acme/sandbox:1.2"})
    assert sbx.image_ref() == "ghcr.io/acme/sandbox:1.2"
    sbx.warm(6, project_id=9)
    _join_warm()
    assert docker.pulls == ["ghcr.io/acme/sandbox:1.2"] and docker.builds == []
    assert docker.containers["phonos-sbx-p9"]["Config"]["Image"] == "ghcr.io/acme/sandbox:1.2"


def test_idle_removal_uses_the_operator_time_and_can_drop_the_image(docker):
    sbx.configure({"sandbox_idle_minutes": 5, "sandbox_idle_image": "remove", "sandbox_image": "reg/sbx:1"})
    docker.images.add("reg/sbx:1")
    sbx.ensure(4)
    started = sbx._last_used[4]
    assert sbx.reap_idle(now=started + 4 * 60) == []          # 4 min: still warm
    assert sbx.reap_idle(now=started + 5 * 60 + 1) == [4]     # 5 min: gone, with its storage
    assert "phonos-sbx-u4" not in docker.containers and "phonos-sbx-u4-files" not in docker.volumes
    assert docker.deleted_images == ["reg/sbx:1"]
    # the next session downloads the image again and deploys
    sbx.warm(4)
    _join_warm()
    assert docker.pulls == ["reg/sbx:1"] and docker.containers["phonos-sbx-u4"]["State"]["Running"]


def test_image_is_kept_by_default(docker):
    docker.images.add(sbx.image_ref())
    sbx.ensure(4)
    sbx.reap_idle(now=sbx._last_used[4] + sbx.IDLE_SECONDS + 1)
    assert docker.deleted_images == []


def test_orphans_left_by_a_restart_are_reaped(docker):
    docker.images.add(sbx.image_ref())
    sbx.ensure(8)
    docker.containers["phonos-sbx-u8"]["Created"] = int(time.time()) - sbx.IDLE_SECONDS - 10
    sbx._last_used.clear()  # a new process: it never saw this container
    assert sbx.reap_orphans() == 0
    assert "phonos-sbx-u8" not in docker.containers


def test_a_busy_container_is_not_reaped(docker):
    docker.images.add(sbx.image_ref())
    sbx.ensure(3)
    with sbx.running(3):
        assert sbx.reap_idle(now=sbx._last_used[3] + sbx.IDLE_SECONDS + 1) == []
    assert "phonos-sbx-u3" in docker.containers
