"""FyreFly Cloud API keys (relay side, roadmap tasks 56 + 57): who may use the cloud GPU pool, within which limits.

A key looks like ``ffc_<id>_<secret>``. Only a SHA-256 hash of the whole key is stored; the key itself is shown
once when it is created (or rotated). Keys live in the ledger table ``ffc_keys`` (see ``ffc_ledger``) and belong
to an account (customer); keys made before accounts existed are moved into the internal account on first use.

Limits per key:
* total budget (USD, 0 = none) and monthly budget (USD, 0 = none, resets on the 1st, UTC); the account can add a
  monthly budget over all its keys. At least one budget must apply. A warning alert fires at ``warn_pct``.
* parallel requests (per relay process) and requests per minute
* scopes: ``run`` (run and warm models) and ``read`` (account, models, prices, usage)
* allowed models (empty = all the pool can run), allowed client networks (CIDR, empty = any), expiry
* rotation: a new key with the same settings; the old one keeps working for a grace period, then stops

What a request costs is booked by ``ffc_ledger``: GPU time × the VM's price × (1 + account markup), plus a share
of the VM's overhead when the VM is deleted.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import re
import secrets
import threading
import time
from collections import deque
from typing import Any, Deque, Dict, List, Optional, Tuple

from . import ffc_ledger as led

KEYS_KEY = "fyrefly_cloud_keys"          # the old JSON store (lab setting), read once for the migration
MIGRATED_KEY = "fyrefly_cloud_keys_migrated"
SCOPES = ("read", "run")
_TOKEN_RE = re.compile(r"^ffc_([0-9a-f]{8})_([A-Za-z0-9_-]{30,60})$")
_MODEL_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_LOCK = threading.RLock()
_ACTIVE: Dict[str, int] = {}
_RATE: Dict[str, Deque[float]] = {}
_TOUCH: Dict[str, Tuple[float, str]] = {}


class KeyError_(PermissionError):
    """The key cannot be used. The message is safe to show the caller; ``code`` is stable for programs."""

    def __init__(self, message: str, code: str = "key_invalid", http: int = 401, retry_after: Optional[int] = None):
        super().__init__(message)
        self.code = code
        self.http = http
        self.retry_after = retry_after


def _sha(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def _now() -> float:
    return time.time()


# =========================================================================== storage
_JSON_FIELDS = {"scopes": list(SCOPES), "allowed_models": [], "allowed_cidrs": []}


def _decode(row: Dict[str, Any]) -> Dict[str, Any]:
    rec = dict(row)
    for f, default in _JSON_FIELDS.items():
        rec[f] = led._j(rec.get(f), list(default))  # noqa: SLF001
    for f in ("budget_usd", "monthly_budget_usd", "spent_usd", "warn_pct"):
        rec[f] = float(rec.get(f) or 0)
    for f in ("max_concurrent", "rate_per_min", "requests", "max_request_minutes"):
        rec[f] = int(rec.get(f) or 0)
    rec["expires"] = float(rec.get("expires") or 0)
    return rec


def migrate(db) -> int:
    """Move keys from the old lab-setting JSON into ``ffc_keys`` (internal account), once."""
    from . import remote_workers as rw

    led.ensure_schema(db)
    led.ensure_default_account(db)
    if rw._get(db, MIGRATED_KEY, "") == "1":  # noqa: SLF001
        return 0
    n = 0
    with _LOCK:
        for kid, rec in (rw._get(db, KEYS_KEY, {}) or {}).items():  # noqa: SLF001
            if not isinstance(rec, dict) or not rec.get("hash"):
                continue
            if db.execute("SELECT 1 FROM ffc_keys WHERE id = %s", (kid,)).fetchone():
                continue
            db.execute("INSERT INTO ffc_keys (id, account_id, name, hash, created, revoked, expires, budget_usd, "
                       "monthly_budget_usd, warn_pct, max_concurrent, rate_per_min, scopes, allowed_models, allowed_cidrs, "
                       "notes, last_used, spent_usd, requests) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 0, 80, %s, 120, %s, "
                       "%s, '[]', %s, %s, %s, %s)",
                       (kid, led.DEFAULT_ACCOUNT, rec.get("name") or kid, rec["hash"], rec.get("created") or _now(),
                        rec.get("revoked"), rec.get("expires") or 0, float(rec.get("budget_usd") or 0),
                        int(rec.get("max_concurrent") or 2), json.dumps(list(SCOPES)),
                        json.dumps(rec.get("allowed_models") or []), "Moved from the first key store.",
                        rec.get("last_used"), float(rec.get("spent_usd") or 0), int(rec.get("requests") or 0)))
            n += 1
        db.commit()
        rw._set(db, MIGRATED_KEY, "1")  # noqa: SLF001
    return n


def _ready(db) -> None:
    led.ensure_schema(db)
    try:
        from flask import g, has_app_context

        if has_app_context() and getattr(g, "_ffc_keys_ready", None) is db:
            return
        migrate(db)
        if has_app_context():
            g._ffc_keys_ready = db
    except RuntimeError:
        migrate(db)


def all_keys(db) -> List[Dict[str, Any]]:
    _ready(db)
    return [_decode(r) for r in led._rows(db.execute("SELECT * FROM ffc_keys ORDER BY created DESC"))]  # noqa: SLF001


def keys(db) -> Dict[str, Dict[str, Any]]:
    return {k["id"]: k for k in all_keys(db)}


def get_key(db, kid: str) -> Optional[Dict[str, Any]]:
    _ready(db)
    row = led._row(db.execute("SELECT * FROM ffc_keys WHERE id = %s", (kid,)).fetchone())  # noqa: SLF001
    return _decode(row) if row else None


def status_of(db, rec: Dict[str, Any], month_spent: Optional[float] = None) -> str:
    now = _now()
    if rec.get("revoked"):
        return "revoked"
    if rec.get("grace_until") and float(rec["grace_until"]) < now:
        return "replaced"
    if rec.get("expires") and rec["expires"] < now:
        return "expired"
    if rec.get("budget_usd") and rec["spent_usd"] >= rec["budget_usd"]:
        return "budget used up"
    if rec.get("monthly_budget_usd"):
        spent = led.key_month_spend(db, rec["id"]) if month_spent is None else month_spent
        if spent >= rec["monthly_budget_usd"]:
            return "monthly budget used up"
    if rec.get("grace_until"):
        return "rotating"
    return "active"


def public(rec: Dict[str, Any], db=None) -> Dict[str, Any]:
    """What the console may show (never the hash)."""
    out = {k: rec.get(k) for k in ("id", "account_id", "name", "created", "revoked", "budget_usd", "monthly_budget_usd",
                                   "warn_pct", "spent_usd", "max_concurrent", "rate_per_min", "scopes", "allowed_models",
                                   "allowed_cidrs", "notes", "expires", "last_used", "last_ip", "requests",
                                   "max_request_minutes",
                                   "replaced_by", "grace_until")}
    out["prefix"] = f"ffc_{rec['id']}_…"
    out["active"] = _ACTIVE.get(rec["id"], 0)
    if db is not None:
        out["month_spent_usd"] = led.key_month_spend(db, rec["id"])
        out["status"] = status_of(db, rec, out["month_spent_usd"])
    else:
        out["status"] = "revoked" if rec.get("revoked") else "active"
    return out


# =========================================================================== validation
def _num(v: Any, lo: float, hi: float, msg: str, integer: bool = False) -> float:
    try:
        x = int(v) if integer else round(float(v), 2)
    except (TypeError, ValueError):
        raise ValueError(msg) from None
    if not lo <= x <= hi:
        raise ValueError(msg)
    return x


def _models(v: Any) -> List[str]:
    if not v:
        return []
    items = v if isinstance(v, list) else str(v).split(",")
    return sorted({str(m).strip() for m in items if _MODEL_RE.match(str(m).strip())})


def _scopes(v: Any) -> List[str]:
    if v is None:
        return list(SCOPES)
    items = v if isinstance(v, list) else str(v).split(",")
    out = sorted({str(s).strip() for s in items if str(s).strip()})
    bad = [s for s in out if s not in SCOPES]
    if bad or not out:
        raise ValueError("Scopes must be one or both of: run, read.")
    return out


def _cidrs(v: Any) -> List[str]:
    if not v:
        return []
    items = v if isinstance(v, list) else re.split(r"[,\s]+", str(v))
    out = []
    for s in items:
        s = str(s).strip()
        if not s:
            continue
        try:
            out.append(str(ipaddress.ip_network(s, strict=False)))
        except ValueError:
            raise ValueError(f'"{s}" is not an IP address or network (for example 192.168.178.0/24).') from None
    return sorted(set(out))[:20]


def _fields(db, data: Dict[str, Any], partial: bool) -> Dict[str, Any]:
    f: Dict[str, Any] = {}
    if "name" in data or not partial:
        name = re.sub(r"[^\w .@()+-]", "", str(data.get("name") or "").strip(), flags=re.UNICODE)[:80]
        if not name:
            raise ValueError("Give the key a name (who or what it is for).")
        f["name"] = name
    if "account_id" in data or not partial:
        aid = str(data.get("account_id") or led.DEFAULT_ACCOUNT)
        acc = led.get_account(db, aid)
        if not acc:
            raise ValueError("Unknown account.")
        if acc.get("archived"):
            raise ValueError("That account is archived.")
        f["account_id"] = aid
    if "budget_usd" in data or not partial:
        f["budget_usd"] = _num(data.get("budget_usd") or 0, 0, 100000, "The total budget must be between 0 and 100000 USD.")
    if "monthly_budget_usd" in data or not partial:
        f["monthly_budget_usd"] = _num(data.get("monthly_budget_usd") or 0, 0, 100000,
                                       "The monthly budget must be between 0 and 100000 USD.")
    if "warn_pct" in data or not partial:
        f["warn_pct"] = _num(data.get("warn_pct", 80), 10, 100, "Warn at must be between 10 and 100 %.")
    if "max_concurrent" in data or not partial:
        f["max_concurrent"] = _num(data.get("max_concurrent") or 2, 1, 20, "Parallel requests must be between 1 and 20.", True)
    if "rate_per_min" in data or not partial:
        f["rate_per_min"] = _num(data.get("rate_per_min") or 120, 1, 6000, "Requests per minute must be between 1 and 6000.", True)
    if "max_request_minutes" in data or not partial:
        f["max_request_minutes"] = _num(data.get("max_request_minutes") or 0, 0, 240,
                                        "Max execution time must be between 0 (pool limit) and 240 minutes.", True)
    if "scopes" in data or not partial:
        f["scopes"] = json.dumps(_scopes(data.get("scopes")))
    if "allowed_models" in data or not partial:
        f["allowed_models"] = json.dumps(_models(data.get("allowed_models")))
    if "allowed_cidrs" in data or not partial:
        f["allowed_cidrs"] = json.dumps(_cidrs(data.get("allowed_cidrs")))
    if "notes" in data or not partial:
        f["notes"] = str(data.get("notes") or "").strip()[:1000]
    if "days_valid" in data or not partial:
        days = _num(data.get("days_valid") or 0, 0, 3650, "Validity must be between 0 (no expiry) and 3650 days.", True)
        f["expires"] = _now() + days * 86400 if days else 0
    return f


def _check_some_budget(db, rec: Dict[str, Any]) -> None:
    acc = led.get_account(db, rec.get("account_id") or led.DEFAULT_ACCOUNT) or {}
    if not (float(rec.get("budget_usd") or 0) > 0 or float(rec.get("monthly_budget_usd") or 0) > 0
            or float(acc.get("monthly_budget_usd") or 0) > 0):
        raise ValueError("Set a total or monthly budget for the key (or a monthly budget on its account).")


# =========================================================================== create / change / rotate / revoke
def create_key(db, name: Any, budget_usd: Any = 0, *, max_concurrent: Any = 2, allowed_models: Any = None,
               days_valid: Any = 0, **more: Any) -> Tuple[str, Dict[str, Any]]:
    _ready(db)
    data = {"name": name, "budget_usd": budget_usd, "max_concurrent": max_concurrent, "allowed_models": allowed_models,
            "days_valid": days_valid, **more}
    f = _fields(db, data, partial=False)
    _check_some_budget(db, f)
    with _LOCK:
        kid = secrets.token_hex(4)
        while db.execute("SELECT 1 FROM ffc_keys WHERE id = %s", (kid,)).fetchone():
            kid = secrets.token_hex(4)
        token = f"ffc_{kid}_{secrets.token_urlsafe(32)}"
        cols = ["id", "hash", "created", "spent_usd", "requests", *f.keys()]
        vals = [kid, _sha(token), _now(), 0.0, 0, *f.values()]
        db.execute(f"INSERT INTO ffc_keys ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))})",  # noqa: S608
                   tuple(vals))
        db.commit()
    return token, get_key(db, kid) or {}


def update_key(db, kid: str, patch: Dict[str, Any]) -> Dict[str, Any]:
    rec = get_key(db, kid)
    if not rec:
        raise ValueError("Unknown key.")
    allowed = {"name", "account_id", "budget_usd", "monthly_budget_usd", "warn_pct", "max_concurrent", "rate_per_min",
               "scopes", "allowed_models", "allowed_cidrs", "notes", "days_valid", "max_request_minutes"}
    f = _fields(db, {k: v for k, v in (patch or {}).items() if k in allowed}, partial=True)
    if not f:
        return rec
    _check_some_budget(db, {**rec, **{k: v for k, v in f.items() if k in ("budget_usd", "monthly_budget_usd", "account_id")}})
    cols = ", ".join(f"{k} = %s" for k in f)
    db.execute(f"UPDATE ffc_keys SET {cols} WHERE id = %s", (*f.values(), kid))  # noqa: S608 - fixed column names
    db.commit()
    return get_key(db, kid) or {}


def update_budget(db, kid: str, budget_usd: Any) -> Dict[str, Any]:
    return update_key(db, kid, {"budget_usd": budget_usd})


def revoke_key(db, kid: str) -> Dict[str, Any]:
    rec = get_key(db, kid)
    if not rec:
        raise ValueError("Unknown key.")
    if not rec.get("revoked"):
        db.execute("UPDATE ffc_keys SET revoked = %s WHERE id = %s", (_now(), kid))
        db.commit()
    return get_key(db, kid) or {}


def rotate_key(db, kid: str, grace_hours: Any = 24) -> Tuple[str, Dict[str, Any]]:
    """A new key with the same settings and account; the old one works for ``grace_hours`` more, then stops.
    Spend so far stays on the old key (the account's monthly budget covers both)."""
    rec = get_key(db, kid)
    if not rec:
        raise ValueError("Unknown key.")
    if rec.get("revoked") or rec.get("replaced_by"):
        raise ValueError("Only an active key that was not rotated yet can be rotated.")
    grace = _num(grace_hours, 0, 720, "The grace period must be between 0 and 720 hours.")
    remaining_total = max(0.0, rec["budget_usd"] - rec["spent_usd"]) if rec["budget_usd"] else 0
    token, new = create_key(
        db, rec["name"], round(remaining_total, 2) if rec["budget_usd"] else 0, account_id=rec["account_id"],
        monthly_budget_usd=rec["monthly_budget_usd"], warn_pct=rec["warn_pct"], max_concurrent=rec["max_concurrent"],
        rate_per_min=rec["rate_per_min"], max_request_minutes=rec["max_request_minutes"], scopes=rec["scopes"], allowed_models=rec["allowed_models"],
        allowed_cidrs=rec["allowed_cidrs"], notes=(rec.get("notes") or ""),
        days_valid=max(0, int((rec["expires"] - _now()) / 86400) + 1) if rec["expires"] else 0)
    db.execute("UPDATE ffc_keys SET replaced_by = %s, grace_until = %s WHERE id = %s",
               (new["id"], _now() + grace * 3600, kid))
    db.commit()
    return token, new


# =========================================================================== using a key
def _ip_ok(rec: Dict[str, Any], ip: Optional[str]) -> bool:
    nets = rec.get("allowed_cidrs") or []
    if not nets:
        return True
    try:
        addr = ipaddress.ip_address((ip or "").replace("::ffff:", ""))
    except ValueError:
        return False
    return any(addr in ipaddress.ip_network(n) for n in nets if ipaddress.ip_network(n).version == addr.version)


def verify(db, authorization: Optional[str], ip: Optional[str] = None, scope: Optional[str] = None) -> Dict[str, Any]:
    """The key record for an ``Authorization: Bearer ffc_…`` header, or KeyError_ with the reason."""
    raw = (authorization or "").strip()
    if raw.lower().startswith("bearer "):
        raw = raw[7:].strip()
    m = _TOKEN_RE.match(raw)
    if not m:
        raise KeyError_("Missing or malformed FyreFly Cloud API key.", "key_missing")
    rec = get_key(db, m.group(1))
    if not rec or not hmac.compare_digest(str(rec.get("hash") or ""), _sha(raw)):
        raise KeyError_("Unknown FyreFly Cloud API key.", "key_invalid")
    if rec.get("revoked"):
        raise KeyError_("This FyreFly Cloud API key was revoked.", "key_revoked")
    if rec.get("grace_until") and float(rec["grace_until"]) < _now():
        raise KeyError_("This FyreFly Cloud API key was replaced by a new one; use the new key.", "key_replaced")
    if rec.get("expires") and rec["expires"] < _now():
        raise KeyError_("This FyreFly Cloud API key has expired.", "key_expired")
    if ip is not None and not _ip_ok(rec, ip):
        raise KeyError_("This key may not be used from this network.", "ip_not_allowed", 403)
    if scope and scope not in rec["scopes"]:
        raise KeyError_(f'This key lacks the "{scope}" scope.', "scope_missing", 403)
    if ip is not None:
        touch(db, rec, ip)
    return rec


def touch(db, rec: Dict[str, Any], ip: str) -> None:
    """Note last use and address (at most every 30 s per key, or when the address changes)."""
    now = _now()
    last = _TOUCH.get(rec["id"])
    if last and now - last[0] < 30 and last[1] == ip:
        return
    _TOUCH[rec["id"]] = (now, ip)
    db.execute("UPDATE ffc_keys SET last_used = %s, last_ip = %s WHERE id = %s", (now, (ip or "")[:64], rec["id"]))
    db.commit()


def max_request_seconds(rec: Dict[str, Any], pool_minutes: Any) -> int:
    """How long one request of this key may run: the pool's limit, or the key's own if it is lower."""
    pool = max(1, int(float(pool_minutes or 60)))
    own = int(rec.get("max_request_minutes") or 0)
    return 60 * (min(pool, own) if own else pool)


def check_model(rec: Dict[str, Any], model_id: str) -> None:
    if rec.get("allowed_models") and model_id not in rec["allowed_models"]:
        raise KeyError_("This key may not use that model.", "model_not_allowed", 403)


def check_budget(rec: Dict[str, Any], db=None) -> None:
    if rec.get("budget_usd") and float(rec.get("spent_usd") or 0) >= float(rec["budget_usd"]):
        raise KeyError_("The total budget of this FyreFly Cloud API key is used up.", "budget_exhausted", 402)
    if db is None:
        return
    if rec.get("monthly_budget_usd") and led.key_month_spend(db, rec["id"]) >= float(rec["monthly_budget_usd"]):
        raise KeyError_("This key's budget for this month is used up; it resets on the 1st (UTC).",
                        "monthly_budget_exhausted", 402)
    acc = led.get_account(db, rec.get("account_id") or led.DEFAULT_ACCOUNT) or {}
    if float(acc.get("monthly_budget_usd") or 0) > 0 and \
            led.account_month_spend(db, acc["id"]) >= float(acc["monthly_budget_usd"]):
        raise KeyError_("Your account's budget for this month is used up; it resets on the 1st (UTC).",
                        "account_budget_exhausted", 402)


def check_rate(rec: Dict[str, Any]) -> None:
    """Sliding one-minute window per key (per relay process)."""
    limit = int(rec.get("rate_per_min") or 120)
    now = _now()
    with _LOCK:
        q = _RATE.setdefault(rec["id"], deque())
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) >= limit:
            raise KeyError_("Too many requests for this key; slow down.", "rate_limited", 429,
                            retry_after=max(1, int(60 - (now - q[0])) + 1))
        q.append(now)


def acquire(rec: Dict[str, Any]) -> None:
    with _LOCK:
        if _ACTIVE.get(rec["id"], 0) >= int(rec.get("max_concurrent") or 1):
            raise KeyError_("Too many parallel requests for this key; try again shortly.", "too_many_parallel", 429,
                            retry_after=5)
        _ACTIVE[rec["id"]] = _ACTIVE.get(rec["id"], 0) + 1


def release(rec: Dict[str, Any]) -> None:
    with _LOCK:
        _ACTIVE[rec["id"]] = max(0, _ACTIVE.get(rec["id"], 0) - 1)


def add_spend(db, kid: str, usd: float, count: bool = True) -> None:
    with _LOCK:
        db.execute("UPDATE ffc_keys SET spent_usd = COALESCE(spent_usd, 0) + %s, requests = COALESCE(requests, 0) + %s, "
                   "last_used = %s WHERE id = %s", (round(max(0.0, float(usd)), 6), 1 if count else 0, _now(), kid))
        db.commit()


def charge(db, kid: str, usd: float) -> None:
    """Add a request's billed cost and count it (kept for older callers; the gateway books through the ledger)."""
    add_spend(db, kid, usd, count=True)
