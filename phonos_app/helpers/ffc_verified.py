"""FyreFly Cloud lists only VERIFIED models.

A model container that builds is not a model that works: on 2026-12-18 Chai-1 failed at ``import torch`` on every cloud
GPU, and AlphaFold2 answered HTTP 200 with pLDDT 37 because it ran without an MSA. Both were listed as available.
Now a model is offered (``GET /api/cloud/v1/models``, Phonos' Model Library cards, boot-on-job) only after a real
prediction passed on a cloud GPU with the model's current recipe.

* **Verified** = an admin recorded a passed check (``mark``): ``deploy/models/smoke_test.py`` against the relay for the
  models that have a quality check (see ``QUALITY_CHECKED``: a plain HTTP 200 is not enough for them).
* **Recipe-bound.** The record carries a hash of the model's Dockerfile, ``server.py`` and the shared
  ``phonos_server.py``. Edit any of them and the model drops out of the list until it is verified again.
* **Grandfathered by use.** The first time this runs, every other model that already answered at least one real
  request on this relay (``ffc_usage``, status 2xx) is recorded as verified with ``basis: "ledger"``. The UI shows the
  basis, so "proven by a quality check" and "has worked before" are never confused.
* **Trial.** An unverified model is neither listed nor callable, except during a trial window an admin opens
  (``begin_trial``, default 2 h) so the check itself can run through the normal pool path.
* ``cloud_pool_settings.require_verified = false`` switches the gate off (every eligible model is listed again).
"""
from __future__ import annotations

import hashlib
import os
import time
from typing import Any, Dict, List

KEY = "cloud_pool_verified"
QUALITY_CHECKED = frozenset({"alphafold2", "chai1"})  # never grandfathered: a green HTTP 200 proves nothing here
TRIAL_MINUTES = 120
_META = "_meta"


def _rw():
    from . import remote_workers as rw

    return rw


def _all(db) -> Dict[str, Any]:
    return _rw()._get(db, KEY, {})  # noqa: SLF001


def _save(db, data: Dict[str, Any]) -> None:
    _rw()._set(db, KEY, data)  # noqa: SLF001


def recipe_hash(model_id: str) -> str:
    """Hash of everything that makes up the container: its recipe folder files and the shared server. "" = no recipe."""
    from .model_catalog import recipe_dockerfile

    dockerfile = recipe_dockerfile(model_id)
    if not os.path.isfile(dockerfile):
        return ""
    folder = os.path.dirname(dockerfile)
    parts = [dockerfile, os.path.join(folder, "server.py"),
             os.path.join(os.path.dirname(folder), "common", "phonos_server.py")]
    h = hashlib.sha256()
    for path in parts:
        try:
            with open(path, "rb") as fh:
                h.update(os.path.basename(path).encode() + b"\0" + fh.read() + b"\0")
        except OSError:
            continue
    return h.hexdigest()[:16]


def seed_from_ledger(db) -> List[str]:
    """Once: models that already answered a real request here count as verified (``basis: ledger``)."""
    data = _all(db)
    if data.get(_META, {}).get("seeded"):
        return []
    done: List[str] = []
    try:
        rows = db.execute("SELECT model, COUNT(*) AS n, MAX(ended) AS last FROM ffc_usage "
                          "WHERE kind = 'run' AND status >= 200 AND status < 300 AND model IS NOT NULL "
                          "GROUP BY model").fetchall()
    except Exception:  # noqa: BLE001 - no ledger table yet: nothing to grandfather
        rows = []
    for row in rows:
        get = (lambda k, row=row: row[k]) if hasattr(row, "keys") else None
        mid = str(get("model") if get else row[0])
        if mid in QUALITY_CHECKED or mid in data or not recipe_hash(mid):
            continue
        n = int(get("n") if get else row[1])
        data[mid] = {"at": time.time(), "by": "system", "basis": "ledger", "recipe": recipe_hash(mid),
                     "note": f"{n} successful request(s) on this relay before the verified list existed"}
        done.append(mid)
    data[_META] = {"seeded": time.time()}
    _save(db, data)
    return done


def records(db) -> Dict[str, Dict[str, Any]]:
    seed_from_ledger(db)
    return {k: v for k, v in _all(db).items() if k != _META and isinstance(v, dict)}


def status(db, model_id: str) -> str:
    """``verified`` | ``trial`` | ``stale`` (recipe changed since) | ``unverified``."""
    rec = records(db).get(model_id) or {}
    if rec.get("recipe"):
        if rec["recipe"] == recipe_hash(model_id):
            return "verified"
    if float(rec.get("trial_until") or 0) > time.time():
        return "trial"
    return "stale" if rec.get("recipe") else "unverified"


def required(db) -> bool:
    from . import cloud_pool as cp

    return bool(cp.settings(db).get("require_verified", True))


def is_verified(db, model_id: str) -> bool:
    return (not required(db)) or status(db, model_id) == "verified"


def runnable(db, model_id: str) -> bool:
    """May a key run/warm this model: verified, or inside an admin's trial window."""
    return (not required(db)) or status(db, model_id) in ("verified", "trial")


def mark(db, model_id: str, *, by: str, basis: str = "smoke", gpu: str = "", note: str = "") -> Dict[str, Any]:
    """Record a passed check for the model's CURRENT recipe."""
    h = recipe_hash(model_id)
    if not h:
        raise ValueError("Unknown model or container recipe missing.")
    records(db)  # seeds first, so a mark is never overwritten by the one-time seed
    data = _all(db)
    data[model_id] = {"at": time.time(), "by": str(by)[:80], "basis": str(basis)[:20], "recipe": h,
                      "gpu": str(gpu)[:80], "note": str(note)[:300]}
    _save(db, data)
    return data[model_id]


def unmark(db, model_id: str) -> None:
    records(db)
    data = _all(db)
    rec = data.get(model_id)
    if isinstance(rec, dict):
        rec.pop("recipe", None)
        rec.pop("trial_until", None)
        rec["unverified_at"] = time.time()
        _save(db, data)


def begin_trial(db, model_id: str, minutes: float = TRIAL_MINUTES) -> float:
    if not recipe_hash(model_id):
        raise ValueError("Unknown model or container recipe missing.")
    records(db)
    data = _all(db)
    rec = data.get(model_id) if isinstance(data.get(model_id), dict) else {}
    rec["trial_until"] = time.time() + max(5.0, min(float(minutes), 24 * 60)) * 60
    data[model_id] = rec
    _save(db, data)
    return rec["trial_until"]


def listing(db) -> List[Dict[str, Any]]:
    """Every model the pool could run technically, with its verification state (for the console and the CLI)."""
    from . import cloud_pool as cp

    recs = records(db)
    out = []
    for mid in cp.eligible_models(db):
        rec = recs.get(mid) or {}
        out.append({"id": mid, "status": status(db, mid), "by": rec.get("by"), "basis": rec.get("basis"),
                    "at": rec.get("at"), "gpu": rec.get("gpu"), "note": rec.get("note"),
                    "quality_check_required": mid in QUALITY_CHECKED})
    return out
