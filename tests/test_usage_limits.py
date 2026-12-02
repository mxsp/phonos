"""Instance usage limits: credits on/off (local labs) and admin-set storage limits."""
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in (ROOT, os.path.join(ROOT, "production")):
    if p not in sys.path:
        sys.path.insert(0, p)

from phonos_app.helpers import usage_limits as ul  # noqa: E402


class FakeDB:
    """Records UPDATE statements; lab settings live in a dict via monkeypatch."""

    def __init__(self):
        self.executed = []

    def execute(self, sql, params=()):
        self.executed.append((" ".join(sql.split()), params))
        return self


@pytest.fixture
def settings(monkeypatch):
    store = {}
    monkeypatch.setattr(ul, "get_lab_setting", lambda db, k, d="": store.get(k, d))
    monkeypatch.setattr(ul, "set_lab_setting", lambda db, k, v: store.__setitem__(k, str(v)))
    monkeypatch.delenv("PHONOS_CREDITS_ENABLED", raising=False)
    return store


def _local(monkeypatch, local: bool):
    cfg = ul._config()
    monkeypatch.setattr(cfg, "LOCAL_LAB_MODE", local, raising=False)


def test_credits_off_by_default_on_local_lab(settings, monkeypatch):
    _local(monkeypatch, True)
    assert ul.credits_enabled(FakeDB()) is False


def test_credits_on_by_default_when_hosted(settings, monkeypatch):
    _local(monkeypatch, False)
    assert ul.credits_enabled(FakeDB()) is True


def test_env_overrides_default(settings, monkeypatch):
    _local(monkeypatch, True)
    monkeypatch.setenv("PHONOS_CREDITS_ENABLED", "1")
    assert ul.credits_enabled(FakeDB()) is True


def test_admin_choice_overrides_env_and_default(settings, monkeypatch):
    _local(monkeypatch, True)
    monkeypatch.setenv("PHONOS_CREDITS_ENABLED", "1")
    settings["credits_enabled"] = "0"
    assert ul.credits_enabled(FakeDB()) is False


def test_disabled_credits_skip_check_and_charge(settings, monkeypatch):
    _local(monkeypatch, True)
    db = FakeDB()
    assert ul.has_enough_credits(db, 0, 500) is True
    ul.charge_credits(db, 7, 500)
    assert db.executed == []


def test_enabled_credits_check_and_charge(settings, monkeypatch):
    _local(monkeypatch, True)
    settings["credits_enabled"] = "1"
    db = FakeDB()
    assert ul.has_enough_credits(db, 10, 500) is False
    assert ul.has_enough_credits(db, 500, 500) is True
    ul.charge_credits(db, 7, 500)
    assert db.executed == [("UPDATE users SET credits = credits - %s WHERE id = %s", (500, 7))]


def test_gb_to_bytes_validates():
    assert ul.gb_to_bytes("2") == 2 * ul.GB
    assert ul.gb_to_bytes(0.5) == ul.GB // 2
    for bad in ("", "abc", 0, -1, 10 ** 9):
        with pytest.raises(ValueError):
            ul.gb_to_bytes(bad)


def test_save_usage_settings_sets_default_storage(settings):
    db = FakeDB()
    changed = ul.save_usage_settings(db, {"credits_enabled": True, "default_storage_gb": 5})
    assert settings["credits_enabled"] == "1"
    assert settings["default_storage_quota_bytes"] == str(5 * ul.GB)
    assert ul.default_storage_quota(db) == 5 * ul.GB
    assert "applied_to_all" not in changed
    assert db.executed == []


def test_apply_storage_to_all_users(settings):
    db = FakeDB()
    changed = ul.save_usage_settings(db, {"default_storage_gb": 3, "apply_storage_to_all": True})
    assert changed["applied_to_all"] is True
    assert db.executed == [("UPDATE users SET storage_quota = %s", (3 * ul.GB,))]


def test_bad_storage_value_is_rejected_and_not_saved(settings):
    with pytest.raises(ValueError):
        ul.save_usage_settings(FakeDB(), {"default_storage_gb": "lots"})
    assert "default_storage_quota_bytes" not in settings


# --- where models run (New Job labels) ------------------------------------
from phonos_app.helpers.model_location import _host_kind, resolve_run_location  # noqa: E402

NIM = {"provider": "NVIDIA NIM", "region": "USA"}


def test_host_kind():
    assert _host_kind("https://health.api.nvidia.com/v1/x") == "nvidia"
    assert _host_kind("http://localhost:8000/x") == "local"
    assert _host_kind("http://127.0.0.1:8000") == "local"
    assert _host_kind("http://boltz2-nim:8000") == "local"
    assert _host_kind("http://192.168.1.20:8000") == "lan"
    assert _host_kind("http://gpu.lab.internal") == "lan"
    assert _host_kind("https://nim.example.org") == "remote"


def test_default_nim_model_runs_in_cloud():
    loc = resolve_run_location({"id": "type-9", "hosted_by": NIM}, {}, "")
    assert loc["kind"] == "cloud" and loc["data_leaves"] is True and "USA" in loc["label"]


def test_local_workers_win():
    loc = resolve_run_location({"id": "type-9", "hosted_by": NIM, "worker_count": 2}, {}, "")
    assert loc["kind"] == "local-worker" and loc["data_leaves"] is False


def test_override_via_alias_points_to_local_container():
    loc = resolve_run_location({"id": "type-9", "hosted_by": NIM}, {"boltz2-enhanced": "http://localhost:8000/predict"}, "")
    assert loc["kind"] == "local-container" and loc["data_leaves"] is False


def test_self_hosted_nim_base_applies_to_nim_models():
    loc = resolve_run_location({"id": "molmim", "hosted_by": NIM}, {}, "http://10.0.0.5:8000/v1")
    assert loc["kind"] == "lan"
