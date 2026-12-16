"""Per-model call timeouts that follow what the model actually needed, not a fixed number.

A model call is not one duration: a warm 7B container answers a CellGemma request in seconds, the same model on a
cold FyreFly GPU first waits for a spot VM, the container pull/load and the model's own start-up — and a fixed
``PHONOS_CELLGEMMA_TIMEOUT`` of 900 s cut exactly those first jobs (2026-12-13) while later ones finished in
seconds. So the limit is derived from this model's own history:

* ``ema``  – exponential moving average of finished calls (seconds), and ``max`` – the slowest one seen;
* the limit is ``max(base, ema × 1.6, max × 1.15)``: a slow-but-normal call never gets cut, and a single
  outlier cannot double it for good (the max decays into the EMA as new calls arrive);
* after a **failed** attempt (timeout or connection refused) the next limit is raised to ``COLD_START_S``,
  because that is what a cold GPU looks like from here; one success brings it back down;
* everything is capped by ``MAX_S``.

State lives in ``lab_settings`` under ``model_time_stats`` so it survives a restart, and is keyed by the model
id (``cellgemma`` today; any model can call :func:`timeout_for`).
"""

from __future__ import annotations

import logging
import time
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

STATS_KEY = "model_time_stats"
BASE_S = 900            # today's fixed limit: the floor, never lower
COLD_START_S = 2700     # a cold FyreFly GPU: rent + pull + load (matches COLD_START_WAIT = 45 min)
MAX_S = 7200
EMA_ALPHA = 0.35
SLOW_FACTOR = 1.6
MAX_FACTOR = 1.15
KEEP = 40               # calls remembered per model (bounded state)


def _rw():
    from . import remote_workers as rw

    return rw


def stats(db) -> Dict[str, Dict[str, Any]]:
    try:
        raw = _rw()._get(db, STATS_KEY, {})  # noqa: SLF001
        return raw if isinstance(raw, dict) else {}
    except Exception:  # noqa: BLE001 - no settings table yet: start empty
        return {}


def record(db, model: str, seconds: float, ok: bool, *, cold_failure: bool = False) -> Dict[str, Any]:
    """Learn from one finished attempt; ``cold_failure`` = timeout/refused (the GPU may simply be booting)."""
    model = str(model or "")
    if not model:
        return {}
    try:
        data = stats(db)
        cur = dict(data.get(model) or {})
        n = int(cur.get("n") or 0)
        ema = float(cur.get("ema") or 0.0)
        took = max(0.0, float(seconds or 0.0))
        if n == 0 or ema <= 0:
            ema = took
        else:
            ema = (1 - EMA_ALPHA) * ema + EMA_ALPHA * took
        cur.update({
            "n": n + 1,
            "ema": round(ema, 1),
            "max": round(max(float(cur.get("max") or 0.0), took), 1),
            "last": round(took, 1),
            "last_ok": bool(ok),
            "last_at": time.time(),
            "cold": bool(cold_failure) or (not ok and took >= COLD_START_S * 0.5),
        })
        data[model] = cur
        if len(data) > KEEP:
            for key in sorted(data, key=lambda k: float(data[k].get("last_at") or 0))[:-KEEP]:
                data.pop(key, None)
        _rw()._set(db, STATS_KEY, data)  # noqa: SLF001
        return cur
    except Exception as exc:  # noqa: BLE001 - timing is advice, never a failure
        logger.info("Could not record the %s call time: %s", model, exc)
        return {}


def timeout_for(db, model: str, *, base: Optional[int] = None, cold: bool = False) -> int:
    """The limit for the next call of this model (see the module docstring)."""
    floor = int(base or BASE_S)
    cur = stats(db).get(str(model or "")) or {}
    wanted = max(floor,
                 int(float(cur.get("ema") or 0) * SLOW_FACTOR),
                 int(float(cur.get("max") or 0) * MAX_FACTOR))
    if cold or (cur.get("cold") and not cur.get("last_ok")):
        wanted = max(wanted, COLD_START_S)
    return max(floor, min(MAX_S, wanted))
