"""FyreFly Cloud API keys (relay side, roadmap task 56): who may use the cloud GPU pool, with what budget.

A key looks like ``ffc_<id>_<secret>``. Only a SHA-256 hash of the whole key is stored; the key itself is shown
once when it is created. Each key has a USD budget (GPU time is charged per request: the VM's price per
hour × the request's duration), a limit of parallel requests, optional allowed models and an expiry date.

Storage: lab setting ``fyrefly_cloud_keys`` (shared by every server process). Parallel-request counters are
per process (the relay runs one process).
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

KEYS_KEY = "fyrefly_cloud_keys"
_TOKEN_RE = re.compile(r"^ffc_([0-9a-f]{8})_([A-Za-z0-9_-]{30,60})$")
_LOCK = threading.RLock()
_ACTIVE: Dict[str, int] = {}


class KeyError_(PermissionError):
    """The key cannot be used; the message is safe to show to the caller."""


def _rw():
    from . import remote_workers as rw

    return rw


def _sha(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def _now() -> float:
    return time.time()


def keys(db) -> Dict[str, Dict[str, Any]]:
    return {k: v for k, v in _rw()._get(db, KEYS_KEY, {}).items() if isinstance(v, dict)}  # noqa: SLF001


def _save(db, data: Dict[str, Dict[str, Any]]) -> None:
    _rw()._set(db, KEYS_KEY, data)  # noqa: SLF001


def public(rec: Dict[str, Any]) -> Dict[str, Any]:
    out = {k: rec.get(k) for k in ("id", "name", "created", "revoked", "budget_usd", "spent_usd", "max_concurrent",
                                   "allowed_models", "expires", "last_used", "requests")}
    out["prefix"] = f"ffc_{rec['id']}_…"
    out["active"] = _ACTIVE.get(rec["id"], 0)
    now = _now()
    out["status"] = ("revoked" if rec.get("revoked") else "expired" if rec.get("expires") and rec["expires"] < now
                     else "budget used up" if float(rec.get("spent_usd") or 0) >= float(rec.get("budget_usd") or 0)
                     else "active")
    return out


def create_key(db, name: Any, budget_usd: Any, *, max_concurrent: Any = 2, allowed_models: Any = None,
               days_valid: Any = 0) -> Tuple[str, Dict[str, Any]]:
    name = re.sub(r"[^\w .@()+-]", "", str(name or "").strip(), flags=re.UNICODE)[:80]
    if not name:
        raise ValueError("Give the key a name (who or what it is for).")
    try:
        budget = round(float(budget_usd), 2)
        conc = int(max_concurrent or 2)
        days = int(days_valid or 0)
    except (TypeError, ValueError):
        raise ValueError("Budget, parallel requests and validity must be numbers.") from None
    if not 0 < budget <= 100000:
        raise ValueError("The budget must be between 0 and 100000 USD.")
    if not 1 <= conc <= 20:
        raise ValueError("Parallel requests must be between 1 and 20.")
    if not 0 <= days <= 3650:
        raise ValueError("Validity must be between 0 (no expiry) and 3650 days.")
    models: List[str] = []
    if allowed_models:
        items = allowed_models if isinstance(allowed_models, list) else str(allowed_models).split(",")
        models = sorted({str(m).strip() for m in items if re.match(r"^[a-z0-9][a-z0-9._-]{0,63}$", str(m).strip())})
    with _LOCK:
        data = keys(db)
        kid = secrets.token_hex(4)
        while kid in data:
            kid = secrets.token_hex(4)
        token = f"ffc_{kid}_{secrets.token_urlsafe(32)}"
        rec = {"id": kid, "name": name, "hash": _sha(token), "created": _now(), "revoked": None,
               "budget_usd": budget, "spent_usd": 0.0, "max_concurrent": conc, "allowed_models": models,
               "expires": _now() + days * 86400 if days else 0, "last_used": None, "requests": 0}
        data[kid] = rec
        _save(db, data)
    return token, rec


def revoke_key(db, kid: str) -> Dict[str, Any]:
    with _LOCK:
        data = keys(db)
        rec = data.get(kid)
        if not rec:
            raise ValueError("Unknown key.")
        rec["revoked"] = rec.get("revoked") or _now()
        _save(db, data)
        return rec


def update_budget(db, kid: str, budget_usd: Any) -> Dict[str, Any]:
    try:
        budget = round(float(budget_usd), 2)
    except (TypeError, ValueError):
        raise ValueError("The budget must be a number.") from None
    if not 0 < budget <= 100000:
        raise ValueError("The budget must be between 0 and 100000 USD.")
    with _LOCK:
        data = keys(db)
        rec = data.get(kid)
        if not rec:
            raise ValueError("Unknown key.")
        rec["budget_usd"] = budget
        _save(db, data)
        return rec


def verify(db, authorization: Optional[str]) -> Dict[str, Any]:
    """The key record for an ``Authorization: Bearer ffc_…`` header, or KeyError_ with the reason."""
    raw = (authorization or "").strip()
    if raw.lower().startswith("bearer "):
        raw = raw[7:].strip()
    m = _TOKEN_RE.match(raw)
    if not m:
        raise KeyError_("Missing or malformed FyreFly Cloud API key.")
    rec = keys(db).get(m.group(1))
    if not rec or not hmac.compare_digest(str(rec.get("hash") or ""), _sha(raw)):
        raise KeyError_("Unknown FyreFly Cloud API key.")
    if rec.get("revoked"):
        raise KeyError_("This FyreFly Cloud API key was revoked.")
    if rec.get("expires") and rec["expires"] < _now():
        raise KeyError_("This FyreFly Cloud API key has expired.")
    return rec


def check_model(rec: Dict[str, Any], model_id: str) -> None:
    if rec.get("allowed_models") and model_id not in rec["allowed_models"]:
        raise KeyError_("This key may not use that model.")


def check_budget(rec: Dict[str, Any]) -> None:
    if float(rec.get("spent_usd") or 0) >= float(rec.get("budget_usd") or 0):
        raise KeyError_("The budget of this FyreFly Cloud API key is used up.")


def acquire(rec: Dict[str, Any]) -> None:
    with _LOCK:
        if _ACTIVE.get(rec["id"], 0) >= int(rec.get("max_concurrent") or 1):
            raise KeyError_("Too many parallel requests for this key; try again shortly.")
        _ACTIVE[rec["id"]] = _ACTIVE.get(rec["id"], 0) + 1


def release(rec: Dict[str, Any]) -> None:
    with _LOCK:
        _ACTIVE[rec["id"]] = max(0, _ACTIVE.get(rec["id"], 0) - 1)


def charge(db, kid: str, usd: float) -> None:
    """Add a request's GPU cost and count it."""
    with _LOCK:
        data = keys(db)
        rec = data.get(kid)
        if not rec:
            return
        rec["spent_usd"] = round(float(rec.get("spent_usd") or 0) + max(0.0, float(usd)), 6)
        rec["requests"] = int(rec.get("requests") or 0) + 1
        rec["last_used"] = _now()
        _save(db, data)
