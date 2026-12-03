"""Self-hosted labs have no plan caps or per-user storage quotas unless an admin turns them on."""
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in (ROOT, os.path.join(ROOT, "production")):
    if p not in sys.path:
        sys.path.insert(0, p)

import plan_service as ps  # noqa: E402
from phonos_app.helpers import usage_limits as ul  # noqa: E402


class FakeDB:
    def execute(self, sql, params=()):
        return self


@pytest.fixture
def instance(monkeypatch):
    """Configure the instance: ``instance(local=True, stripe=False)``."""
    for var in ("PHONOS_PLAN_LIMITS_ENABLED", "PHONOS_STORAGE_LIMITS_ENABLED", "STRIPE_SECRET_KEY"):
        monkeypatch.delenv(var, raising=False)

    def configure(local=True, stripe=False):
        for cfg in {id(ps.Config): ps.Config, id(ul._config()): ul._config()}.values():
            monkeypatch.setattr(cfg, "LOCAL_LAB_MODE", local, raising=False)
            monkeypatch.setattr(cfg, "STRIPE_SECRET_KEY", "sk_test_x" if stripe else None, raising=False)

    return configure


@pytest.fixture
def settings(monkeypatch):
    store = {}
    monkeypatch.setattr(ul, "get_lab_setting", lambda db, k, d="": store.get(k, d))
    monkeypatch.setattr(ul, "set_lab_setting", lambda db, k, v: store.__setitem__(k, str(v)))
    return store


def test_self_hosted_lab_has_no_plan_limits(instance):
    instance(local=True)
    assert ul.is_self_hosted() is True
    assert ps.plan_limits_enabled() is False
    assert ps.get_plan_max_projects("Standard") == ps.UNLIMITED_PROJECTS
    assert ps.is_enterprise_plan("Standard") is True
    assert ps.plan_supports_organizations("Standard") is True
    assert ps.plan_allows_premium_features("Standard") is True


def test_hosted_instance_keeps_plan_limits(instance):
    instance(local=False)
    assert ps.plan_limits_enabled() is True
    assert ps.get_plan_max_projects("Standard") == ps.get_plan_definition("Standard").max_projects
    assert ps.is_enterprise_plan("Standard") is False
    assert ps.plan_supports_organizations("Standard") is False
    assert ps.plan_allows_premium_features("Standard") is False
    assert ps.plan_allows_premium_features("Premium") is True


def test_stripe_key_means_hosted_billing(instance):
    instance(local=True, stripe=True)
    assert ul.is_self_hosted() is False
    assert ps.plan_limits_enabled() is True


def test_env_overrides_plan_limits(instance, monkeypatch):
    instance(local=True)
    monkeypatch.setenv("PHONOS_PLAN_LIMITS_ENABLED", "1")
    assert ps.plan_limits_enabled() is True
    assert ul.plan_limits_enabled() is True
    instance(local=False)
    monkeypatch.setenv("PHONOS_PLAN_LIMITS_ENABLED", "0")
    assert ps.plan_limits_enabled() is False


def test_storage_limits_off_on_self_hosted_lab(instance, settings):
    instance(local=True)
    assert ul.storage_limits_enabled(FakeDB()) is False


def test_storage_limits_on_when_hosted(instance, settings):
    instance(local=False)
    assert ul.storage_limits_enabled(FakeDB()) is True


def test_storage_limits_env_and_admin_choice(instance, settings, monkeypatch):
    instance(local=True)
    monkeypatch.setenv("PHONOS_STORAGE_LIMITS_ENABLED", "true")
    assert ul.storage_limits_enabled(FakeDB()) is True
    settings["storage_limits_enabled"] = "0"  # admin choice wins over env
    assert ul.storage_limits_enabled(FakeDB()) is False


def test_save_usage_settings_stores_storage_switch(instance, settings):
    instance(local=True)
    changed = ul.save_usage_settings(FakeDB(), {"storage_limits_enabled": True})
    assert changed == {"storage_limits_enabled": True}
    assert settings["storage_limits_enabled"] == "1"
    assert ul.storage_limits_enabled(FakeDB()) is True
