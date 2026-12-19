"""FyreFly Cloud lists only verified models (helpers/ffc_verified.py).

    .venv/bin/python -m pytest tests/test_ffc_verified.py -q
"""
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from phonos_app.helpers import cloud_pool as cp  # noqa: E402
from phonos_app.helpers import ffc_verified as fv  # noqa: E402
from phonos_app.helpers import fyrefly_keys as fk  # noqa: E402
from tests.test_cloud_pool import _reset_pool  # noqa: E402
from tests.test_cloud_workers import capp  # noqa: E402,F401
from tests.test_container_manager import _client, flask_app  # noqa: E402,F401
from tests.test_fyrefly_cloud import _db, fapp  # noqa: E402,F401
from tests.test_remote_workers import app, data_dir  # noqa: E402,F401

CPU_MODELS = ["admet-ai", "p2rank"]


def _gate_on(db, **extra):
    """Only two CPU-routed models in the pool, verification required (the default in production)."""
    cp.save_settings(db, {"enabled": True, "cpu_target_id": "w-11223344", "cpu_models": CPU_MODELS,
                          "allowed_models": CPU_MODELS + ["chai1", "alphafold2"], "require_verified": True, **extra})


def test_nothing_is_listed_until_verified(fapp):
    with fapp.app_context():
        db = _db()
        _gate_on(db)
        assert set(cp.eligible_models(db)) >= set(CPU_MODELS)       # technically possible ...
        assert cp.listed_models(db) == []                           # ... but not offered
        assert fv.status(db, "admet-ai") == "unverified"
        fv.mark(db, "admet-ai", by="max", gpu="CPU", note="smoke ok")
        assert cp.listed_models(db) == ["admet-ai"]
        assert fv.status(db, "p2rank") == "unverified"


def test_a_recipe_change_withdraws_the_verification(fapp, monkeypatch):
    with fapp.app_context():
        db = _db()
        _gate_on(db)
        fv.mark(db, "admet-ai", by="max")
        assert fv.status(db, "admet-ai") == "verified"
        monkeypatch.setattr(fv, "recipe_hash", lambda mid: "changed-recipe")
        assert fv.status(db, "admet-ai") == "stale"
        assert cp.listed_models(db) == []


def test_recipe_hash_follows_the_files():
    h = fv.recipe_hash("chai1")
    assert len(h) == 16 and h == fv.recipe_hash("chai1") and h != fv.recipe_hash("alphafold2")
    assert fv.recipe_hash("no-such-model") == ""


def test_models_that_already_worked_are_grandfathered_but_quality_checked_ones_are_not(fapp):
    from phonos_app.helpers import ffc_ledger as led

    with fapp.app_context():
        db = _db()
        led.ensure_schema(db)
        now = time.time()
        for i, mid in enumerate(("admet-ai", "alphafold2", "chai1")):
            db.execute("INSERT INTO ffc_usage (id, kind, key_id, model, started, ended, day, status) "
                       "VALUES (%s, 'run', 'k1', %s, %s, %s, %s, 200)", (f"u{i}", mid, now, now, led.day_of(now)))
        db.execute("INSERT INTO ffc_usage (id, kind, key_id, model, started, ended, day, status) "
                   "VALUES ('u9', 'run', 'k1', 'p2rank', %s, %s, %s, 500)", (now, now, led.day_of(now)))
        db.commit()
        _gate_on(db)
        assert fv.seed_from_ledger(db) == ["admet-ai"]
        assert fv.seed_from_ledger(db) == []                         # once
        recs = fv.records(db)
        assert recs["admet-ai"]["basis"] == "ledger"
        # AlphaFold2 answered 200 on 2026-12-18 with pLDDT 37 (no MSA): an HTTP 200 must not verify it
        assert "alphafold2" not in recs and "chai1" not in recs and "p2rank" not in recs
        assert cp.listed_models(db) == ["admet-ai"]


def test_gateway_lists_only_verified_and_refuses_unverified_runs(fapp):
    with fapp.app_context():
        db = _db()
        token, _ = fk.create_key(db, "gate", 50)
        _gate_on(db)
        fv.mark(db, "admet-ai", by="max")
    hdr = {"Authorization": f"Bearer {token}"}
    c = fapp.test_client()
    ids = [m["id"] for m in c.get("/api/cloud/v1/models", headers=hdr).get_json()["models"]]
    assert ids == ["admet-ai"]
    r = c.post("/api/cloud/v1/run/p2rank/biology/rdk/p2rank/predict", json={}, headers=hdr)
    assert r.status_code == 409 and r.get_json()["error"]["code"] == "not_verified"
    assert c.post("/api/cloud/v1/models/p2rank/warm", headers=hdr).status_code == 409


def test_a_trial_lets_the_check_run_but_does_not_list_the_model(fapp):
    with fapp.app_context():
        db = _db()
        token, _ = fk.create_key(db, "gate", 50)
        _gate_on(db)
        assert not fv.runnable(db, "p2rank")
        fv.begin_trial(db, "p2rank", minutes=30)
        assert fv.runnable(db, "p2rank") and fv.status(db, "p2rank") == "trial"
        assert "p2rank" not in cp.listed_models(db)                  # callable for the check, still not offered
        fv.unmark(db, "p2rank")
        assert not fv.runnable(db, "p2rank")


def test_switching_the_gate_off_lists_everything_eligible(fapp):
    with fapp.app_context():
        db = _db()
        _gate_on(db, require_verified=False)
        assert set(cp.listed_models(db)) == set(cp.eligible_models(db)) >= set(CPU_MODELS)


def test_phonos_stops_listing_a_model_the_relay_no_longer_offers(fapp):
    """An old explicit "dynamic" mode must not keep an unverified model available (the relay would answer 409)."""
    import json

    from phonos_app.helpers import backend_router as br
    from phonos_app.helpers import fyrefly_cloud_client as fcc
    from phonos_app.helpers.lab_accounts import set_lab_setting

    with fapp.app_context():
        db = _db()
        set_lab_setting(db, fcc.SETTINGS_KEY, json.dumps({"url": "https://relay.example", "key": "ffc_test"}))
        br.save_settings(db, {"fyrefly": {"esmfold": {"mode": "dynamic"}, "boltz2": {"mode": "dynamic"}}})
        models = lambda: [{"id": "esmfold", "available": False}, {"id": "boltz2", "available": False}]  # noqa: E731
        # relay list unknown yet (never fetched / relay down): nothing is hidden
        set_lab_setting(db, br.OFFERED_KEY, json.dumps({}))
        assert br.cloud_ready(db, "esmfold") and all(m["available"] for m in br.mark_available(db, models()))
        # the relay offers only verified models: esmfold is not among them
        set_lab_setting(db, br.OFFERED_KEY, json.dumps({"at": 1e12, "ids": ["boltz2"]}))
        assert br.cloud_ready(db, "esmfold") is False and br.cloud_ready(db, "boltz2") is True
        out = {m["id"]: m for m in br.mark_available(db, models())}
        assert out["boltz2"]["available"] is True and out["esmfold"]["available"] is False

