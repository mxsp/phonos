"""Dynamic per-model call limits: the limit follows the model's own history and a cold start."""

import pytest

from phonos_app.helpers import dynamic_timeout as dt


@pytest.fixture
def store(monkeypatch):
    data: dict = {}
    monkeypatch.setattr(dt, "stats", lambda db: data)
    monkeypatch.setattr(dt._rw(), "_get", lambda db, key, default: data)  # noqa: SLF001
    def _set(db, key, value):  # snapshot first: record() passes the same dict it read
        snapshot = {k: dict(v) for k, v in value.items()}
        data.clear()
        data.update(snapshot)

    monkeypatch.setattr(dt._rw(), "_set", _set)  # noqa: SLF001
    return data


def test_the_floor_applies_until_the_model_has_history(store):
    assert dt.timeout_for(None, "cellgemma") == dt.BASE_S
    assert dt.timeout_for(None, "cellgemma", base=1200) == 1200


def test_a_slow_call_raises_the_next_limit_and_a_fast_one_brings_it_back(store):
    dt.record(None, "cellgemma", 4000, True)
    raised = dt.timeout_for(None, "cellgemma")
    assert raised > dt.BASE_S
    for _ in range(20):  # warm, fast calls pull the average down again
        dt.record(None, "cellgemma", 60, True)
    assert dt.timeout_for(None, "cellgemma") < raised
    assert dt.timeout_for(None, "cellgemma") >= dt.BASE_S


def test_a_failed_attempt_gets_the_cold_start_allowance_until_a_success(store):
    dt.record(None, "cellgemma", 900, False, cold_failure=True)
    assert dt.timeout_for(None, "cellgemma") >= dt.COLD_START_S
    dt.record(None, "cellgemma", 12, True)
    assert dt.timeout_for(None, "cellgemma") < dt.COLD_START_S


def test_the_limit_is_capped(store):
    dt.record(None, "cellgemma", 10 ** 6, True)
    assert dt.timeout_for(None, "cellgemma") == dt.MAX_S


def test_recording_never_raises_without_a_database(monkeypatch):
    monkeypatch.setattr(dt._rw(), "_get", lambda db, key, default: (_ for _ in ()).throw(RuntimeError("no db")))  # noqa: SLF001
    assert dt.record(None, "cellgemma", 1.0, True) == {}
    assert dt.timeout_for(None, "cellgemma") == dt.BASE_S
