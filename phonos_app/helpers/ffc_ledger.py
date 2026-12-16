"""FyreFly Cloud ledger (roadmap task 57): what the Nebius pool cost, and for whom.

One source of truth for the relay's money, in SQL tables (SQLite or PostgreSQL, like the rest of Phonos):

* ``ffc_accounts``     customers. A key belongs to one account; the account sets the markup and a monthly budget.
* ``ffc_vm_sessions``  one row per rented GPU: region, GPU, $/h, time per phase (booting, setting_up, deploying,
                       serving, idle), cost, why it ended.
* ``ffc_cost_daily``   VM cost per UTC day (a VM that runs over midnight counts on both days).
* ``ffc_usage``        one row per request (kind ``run``) and one per key and VM for the overhead share (kind
                       ``overhead``).
* ``ffc_demand``       which key asked for which model when (to share the overhead of a VM nobody ran a job on).
* ``ffc_alerts``       budget and cap warnings at 50 / 80 / 100 %, one per thing and period.

Money (owner decisions 2026-12-12):
  cost_usd     what Nebius charges: VM price per hour × time.
  overhead     VM time without a request (boot, setup, model build, idle tail). When the VM is deleted it is
               spread over the keys that used that VM, by their GPU seconds; keys that only asked for a model
               (warm, waiting) share it equally. With no such key FyreFly carries it ("unallocated").
  billed_usd   what a key is charged: (cost + overhead share) × (1 + account markup % / 100).
"""
from __future__ import annotations

import csv
import datetime as _dt
import io
import json
import logging
import secrets
import threading
import time
from typing import Any, Dict, Iterable, List, Optional

logger = logging.getLogger(__name__)

_LOCK = threading.RLock()
DEFAULT_ACCOUNT = "default"
ALERT_LEVELS = (50, 80, 100)
PHASES = ("booting", "waking", "setting_up", "deploying", "serving", "idle", "stopped")

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS ffc_accounts (
        id TEXT PRIMARY KEY, name TEXT NOT NULL, contact TEXT DEFAULT '', markup_pct DOUBLE PRECISION DEFAULT 0,
        monthly_budget_usd DOUBLE PRECISION DEFAULT 0, notes TEXT DEFAULT '', created DOUBLE PRECISION,
        archived DOUBLE PRECISION)""",
    """CREATE TABLE IF NOT EXISTS ffc_keys (
        id TEXT PRIMARY KEY, account_id TEXT NOT NULL, name TEXT NOT NULL, hash TEXT NOT NULL,
        created DOUBLE PRECISION, revoked DOUBLE PRECISION, expires DOUBLE PRECISION DEFAULT 0,
        budget_usd DOUBLE PRECISION DEFAULT 0, monthly_budget_usd DOUBLE PRECISION DEFAULT 0,
        warn_pct DOUBLE PRECISION DEFAULT 80, max_concurrent INTEGER DEFAULT 2, rate_per_min INTEGER DEFAULT 120,
        scopes TEXT, allowed_models TEXT, allowed_cidrs TEXT, notes TEXT DEFAULT '', last_used DOUBLE PRECISION,
        last_ip TEXT, replaced_by TEXT, grace_until DOUBLE PRECISION, spent_usd DOUBLE PRECISION DEFAULT 0,
        requests INTEGER DEFAULT 0)""",
    """CREATE TABLE IF NOT EXISTS ffc_vm_sessions (
        id TEXT PRIMARY KEY, region TEXT, platform TEXT, gpu TEXT, price_per_hour DOUBLE PRECISION, models TEXT,
        created DOUBLE PRECISION, ready_at DOUBLE PRECISION, ended DOUBLE PRECISION, end_reason TEXT,
        cost_usd DOUBLE PRECISION DEFAULT 0, phases TEXT, allocated DOUBLE PRECISION)""",
    """CREATE TABLE IF NOT EXISTS ffc_usage (
        id TEXT PRIMARY KEY, kind TEXT NOT NULL, key_id TEXT, account_id TEXT, model TEXT, vm_session TEXT,
        started DOUBLE PRECISION, ended DOUBLE PRECISION, day TEXT, gpu_seconds DOUBLE PRECISION DEFAULT 0,
        cost_usd DOUBLE PRECISION DEFAULT 0, billed_usd DOUBLE PRECISION DEFAULT 0, status INTEGER,
        client_tag TEXT DEFAULT '')""",
    "CREATE INDEX IF NOT EXISTS ffc_usage_day ON ffc_usage (day)",
    "CREATE INDEX IF NOT EXISTS ffc_usage_key_day ON ffc_usage (key_id, day)",
    "CREATE INDEX IF NOT EXISTS ffc_usage_vm ON ffc_usage (vm_session)",
    """CREATE TABLE IF NOT EXISTS ffc_cost_daily (
        day TEXT NOT NULL, vm_session TEXT NOT NULL, cost_usd DOUBLE PRECISION DEFAULT 0,
        PRIMARY KEY (day, vm_session))""",
    """CREATE TABLE IF NOT EXISTS ffc_demand (
        model TEXT NOT NULL, key_id TEXT NOT NULL, first_at DOUBLE PRECISION, last_at DOUBLE PRECISION,
        PRIMARY KEY (model, key_id))""",
    """CREATE TABLE IF NOT EXISTS ffc_alerts (
        id TEXT PRIMARY KEY, at DOUBLE PRECISION, kind TEXT, ref TEXT, period TEXT, level INTEGER, message TEXT,
        acked DOUBLE PRECISION)""",
)


_ADDED_COLUMNS = (
    ("ffc_keys", "max_request_minutes", "INTEGER DEFAULT 0"),   # task 57: 0 = the pool's limit
    ("ffc_vm_sessions", "account_id", "TEXT"),                  # whose GPU it was (GPUs are never shared)
    ("ffc_vm_sessions", "storage_cost_usd", "DOUBLE PRECISION DEFAULT 0"),  # parked/boot disk storage estimate
    ("ffc_vm_sessions", "wake_count", "INTEGER DEFAULT 0"),     # how many times a hibernated VM was woken
)


# =========================================================================== basics
def _now() -> float:
    return time.time()


def day_of(ts: float) -> str:
    return _dt.datetime.fromtimestamp(ts, _dt.timezone.utc).strftime("%Y-%m-%d")


def month_of(ts: float) -> str:
    return day_of(ts)[:7]


def _month_bounds(month: str) -> tuple:
    """('YYYY-MM-01', 'YYYY-MM-31'-ish) as day strings, plus the number of days in the month."""
    y, m = (int(x) for x in month.split("-"))
    first = _dt.date(y, m, 1)
    nxt = _dt.date(y + (m == 12), m % 12 + 1, 1)
    days = (nxt - first).days
    return first.isoformat(), (nxt - _dt.timedelta(days=1)).isoformat(), days


def valid_month(month: Any) -> str:
    s = str(month or "").strip()
    try:
        _month_bounds(s)
        if len(s) != 7:
            raise ValueError
    except (ValueError, TypeError):
        raise ValueError("Month must look like 2026-12.") from None
    return s


def _row(r: Any) -> Dict[str, Any]:
    if r is None:
        return {}
    if isinstance(r, dict):
        return dict(r)
    if hasattr(r, "keys"):
        return {k: r[k] for k in r.keys()}
    return {}


def _rows(cur) -> List[Dict[str, Any]]:
    return [_row(r) for r in (cur.fetchall() or [])]


def _j(v: Any, default: Any) -> Any:
    if v is None or v == "":
        return default
    if isinstance(v, (list, dict)):
        return v
    try:
        out = json.loads(v)
        return out if isinstance(out, type(default)) else default
    except (TypeError, ValueError):
        return default


def ensure_schema(db) -> None:
    """CREATE TABLE IF NOT EXISTS for every ledger table. Cheap; remembered per request when there is one."""
    try:
        from flask import g, has_app_context

        if has_app_context() and getattr(g, "_ffc_schema_db", None) is db:
            return
    except Exception:  # noqa: BLE001
        g = None  # type: ignore
    for stmt in _SCHEMA:
        db.execute(stmt)
    db.commit()
    from .lab_accounts import _column_exists

    for table, col, ddl in _ADDED_COLUMNS:  # columns added after the first release of a table
        if not _column_exists(db, table, col):
            db.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
            db.commit()
    try:
        from flask import has_app_context

        if has_app_context():
            g._ffc_schema_db = db  # type: ignore[union-attr]
    except Exception:  # noqa: BLE001
        pass


def _r(x: Any, nd: int = 6) -> float:
    try:
        return round(float(x or 0), nd)
    except (TypeError, ValueError):
        return 0.0


# =========================================================================== accounts
def _clean_name(v: Any, limit: int = 80) -> str:
    import re

    return re.sub(r"[^\w .@()+&/,-]", "", str(v or "").strip(), flags=re.UNICODE)[:limit]


def accounts(db, include_archived: bool = True) -> List[Dict[str, Any]]:
    ensure_schema(db)
    ensure_default_account(db)
    rows = _rows(db.execute("SELECT * FROM ffc_accounts ORDER BY created"))
    return [a for a in rows if include_archived or not a.get("archived")]


def get_account(db, aid: str) -> Optional[Dict[str, Any]]:
    ensure_schema(db)
    return _row(db.execute("SELECT * FROM ffc_accounts WHERE id = %s", (aid,)).fetchone()) or None


def ensure_default_account(db) -> None:
    if not db.execute("SELECT 1 FROM ffc_accounts WHERE id = %s", (DEFAULT_ACCOUNT,)).fetchone():
        db.execute("INSERT INTO ffc_accounts (id, name, contact, markup_pct, monthly_budget_usd, notes, created) "
                   "VALUES (%s, %s, '', 0, 0, %s, %s)",
                   (DEFAULT_ACCOUNT, "FyreFly (internal)", "Keys made before accounts existed.", _now()))
        db.commit()


def _account_fields(data: Dict[str, Any], partial: bool) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    if "name" in data or not partial:
        name = _clean_name(data.get("name"))
        if not name:
            raise ValueError("Give the account a name (customer or team).")
        out["name"] = name
    if "contact" in data:
        out["contact"] = str(data.get("contact") or "").strip()[:200]
    if "notes" in data:
        out["notes"] = str(data.get("notes") or "").strip()[:1000]
    for k, lo, hi, label in (("markup_pct", 0, 1000, "Markup must be between 0 and 1000 %."),
                             ("monthly_budget_usd", 0, 1_000_000, "The monthly budget must be between 0 and 1000000 USD.")):
        if k in data or (not partial and k == "markup_pct"):
            try:
                v = round(float(data.get(k) or 0), 2)
            except (TypeError, ValueError):
                raise ValueError(label) from None
            if not lo <= v <= hi:
                raise ValueError(label)
            out[k] = v
    return out


def create_account(db, data: Dict[str, Any]) -> Dict[str, Any]:
    ensure_schema(db)
    f = _account_fields(data or {}, partial=False)
    with _LOCK:
        aid = "acc_" + secrets.token_hex(4)
        db.execute("INSERT INTO ffc_accounts (id, name, contact, markup_pct, monthly_budget_usd, notes, created) "
                   "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                   (aid, f["name"], f.get("contact", ""), f.get("markup_pct", 0), f.get("monthly_budget_usd", 0),
                    f.get("notes", ""), _now()))
        db.commit()
    return get_account(db, aid) or {}


def update_account(db, aid: str, data: Dict[str, Any]) -> Dict[str, Any]:
    ensure_schema(db)
    if not get_account(db, aid):
        raise ValueError("Unknown account.")
    f = _account_fields(data or {}, partial=True)
    if "archived" in (data or {}):
        if aid == DEFAULT_ACCOUNT and data["archived"]:
            raise ValueError("The internal account cannot be archived.")
        f["archived"] = _now() if data["archived"] else None
    if f:
        cols = ", ".join(f"{k} = %s" for k in f)
        db.execute(f"UPDATE ffc_accounts SET {cols} WHERE id = %s", (*f.values(), aid))  # noqa: S608 - fixed names
        db.commit()
    return get_account(db, aid) or {}


def markup_factor(db, aid: Optional[str]) -> float:
    acc = get_account(db, aid or DEFAULT_ACCOUNT) or {}
    return 1.0 + max(0.0, float(acc.get("markup_pct") or 0)) / 100.0


# =========================================================================== VM sessions (written by the pool)
def vm_opened(db, vm: Dict[str, Any]) -> None:
    ensure_schema(db)
    try:
        db.execute("INSERT INTO ffc_vm_sessions (id, region, platform, gpu, price_per_hour, models, created, phases, "
                   "cost_usd, account_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 0, %s)",
                   (vm["id"], vm.get("region"), vm.get("platform"), vm.get("gpu"), _r(vm.get("price_per_hour"), 4),
                    json.dumps(list(vm.get("models") or [])), float(vm.get("created") or _now()), "{}",
                    vm.get("account_id") or DEFAULT_ACCOUNT))
        db.commit()
    except Exception as exc:  # noqa: BLE001 - a duplicate after a restart is fine
        logger.debug("ffc ledger: vm_opened %s: %s", vm.get("id"), exc)
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass


def vm_accrue(db, vm: Dict[str, Any], usd: float, seconds: float, phase: str, now: float,
              *, storage_usd: float = 0.0) -> None:
    """Add one tick's cost and time to the VM's session (and to today's cost row)."""
    if usd <= 0 and storage_usd <= 0 and seconds <= 0:
        return
    ensure_schema(db)
    sid = vm["id"]
    row = _row(db.execute("SELECT cost_usd, storage_cost_usd, phases, models FROM ffc_vm_sessions WHERE id = %s",
                          (sid,)).fetchone())
    if not row:
        vm_opened(db, vm)
        row = {"cost_usd": 0, "storage_cost_usd": 0, "phases": "{}", "models": "[]"}
    phases = _j(row.get("phases"), {})
    phases[phase] = round(float(phases.get(phase) or 0) + seconds, 1)
    models = sorted(set(_j(row.get("models"), [])) | set(vm.get("models") or []) | set(vm.get("cached_models") or []))
    wakes = int(vm.get("wake_count") or 0)
    db.execute(
        "UPDATE ffc_vm_sessions SET cost_usd = %s, storage_cost_usd = %s, wake_count = %s, phases = %s, models = %s "
        "WHERE id = %s",
        (_r(float(row.get("cost_usd") or 0) + usd), _r(float(row.get("storage_cost_usd") or 0) + storage_usd),
         wakes, json.dumps(phases), json.dumps(models), sid),
    )
    if usd > 0:
        day = day_of(now)
        db.execute("INSERT INTO ffc_cost_daily (day, vm_session, cost_usd) VALUES (%s, %s, %s) "
                   "ON CONFLICT (day, vm_session) DO UPDATE SET cost_usd = ffc_cost_daily.cost_usd + excluded.cost_usd "
                   "RETURNING day",
                   (day, sid, _r(usd)))
    db.commit()


def vm_ready(db, vm_id: str, now: float) -> None:
    ensure_schema(db)
    db.execute("UPDATE ffc_vm_sessions SET ready_at = %s WHERE id = %s AND ready_at IS NULL", (now, vm_id))
    db.commit()


def vm_closed(db, vm: Dict[str, Any], reason: str, now: float) -> None:
    """The VM is gone: note why, then spread its overhead over the keys that used or wanted it."""
    ensure_schema(db)
    db.execute("UPDATE ffc_vm_sessions SET ended = %s, end_reason = %s WHERE id = %s AND ended IS NULL",
               (now, (reason or "idle")[:300], vm["id"]))
    db.commit()
    allocate_overhead(db, vm["id"])


def allocate_overhead(db, sid: str) -> Dict[str, Any]:
    """Overhead = session cost − request cost. Shared by GPU seconds among keys that ran requests on it, else
    equally among keys that asked for one of its models while it lived, else carried by FyreFly. Runs once."""
    with _LOCK:
        s = _row(db.execute("SELECT * FROM ffc_vm_sessions WHERE id = %s", (sid,)).fetchone())
        if not s or s.get("allocated") is not None or s.get("ended") is None:
            return {}
        runs = _rows(db.execute("SELECT key_id, account_id, gpu_seconds, cost_usd FROM ffc_usage "
                                "WHERE vm_session = %s AND kind = 'run'", (sid,)))
        overhead = max(0.0, float(s.get("cost_usd") or 0) - sum(float(r.get("cost_usd") or 0) for r in runs))
        weights: Dict[str, float] = {}
        for r in runs:
            if r.get("key_id"):
                weights[r["key_id"]] = weights.get(r["key_id"], 0.0) + max(0.001, float(r.get("gpu_seconds") or 0))
        if not weights:
            models = _j(s.get("models"), [])
            if models:
                marks = ",".join(["%s"] * len(models))
                acc = s.get("account_id") or DEFAULT_ACCOUNT
                for d in _rows(db.execute(f"SELECT DISTINCT d.key_id FROM ffc_demand d JOIN ffc_keys k ON k.id = d.key_id "  # noqa: S608
                                          f"WHERE d.model IN ({marks}) AND d.last_at >= %s AND k.account_id = %s",
                                          (*models, float(s.get("created") or 0), acc))):
                    weights[d["key_id"]] = 1.0
        total = sum(weights.values())
        shares = {}
        if overhead > 0 and total > 0:
            from . import fyrefly_keys as fk

            ended = float(s["ended"])
            for kid, w in weights.items():
                part = overhead * w / total
                rec = fk.get_key(db, kid) or {}
                aid = rec.get("account_id") or DEFAULT_ACCOUNT
                billed = part * markup_factor(db, aid)
                db.execute("INSERT INTO ffc_usage (id, kind, key_id, account_id, model, vm_session, started, ended, day, "
                           "gpu_seconds, cost_usd, billed_usd, status, client_tag) "
                           "VALUES (%s, 'overhead', %s, %s, %s, %s, %s, %s, %s, 0, %s, %s, 0, '')",
                           ("oh_" + secrets.token_hex(8), kid, aid, ",".join(_j(s.get("models"), []))[:200], sid,
                            float(s.get("created") or ended), ended, day_of(ended), _r(part), _r(billed)))
                fk.add_spend(db, kid, billed, count=False)
                shares[kid] = _r(billed)
        db.execute("UPDATE ffc_vm_sessions SET allocated = %s WHERE id = %s", (_r(overhead if shares else 0), sid))
        db.commit()
    for kid in shares:
        check_key_alerts(db, kid)
    return shares


# =========================================================================== usage (written by the gateway)
def record_demand(db, model: str, key_id: str) -> None:
    ensure_schema(db)
    now = _now()
    db.execute("INSERT INTO ffc_demand (model, key_id, first_at, last_at) VALUES (%s, %s, %s, %s) "
               "ON CONFLICT (model, key_id) DO UPDATE SET last_at = excluded.last_at", (model, key_id, now, now))
    db.commit()


def record_run(db, *, rid: str, key: Dict[str, Any], model: str, vm_session: Optional[str], started: float,
               ended: float, price_per_hour: float, status: int, client_tag: str = "") -> Dict[str, float]:
    """One finished request: its GPU time at the VM's price, billed with the account's markup."""
    ensure_schema(db)
    secs = max(0.0, ended - started)
    cost = price_per_hour * secs / 3600
    aid = key.get("account_id") or DEFAULT_ACCOUNT
    billed = cost * markup_factor(db, aid)
    db.execute("INSERT INTO ffc_usage (id, kind, key_id, account_id, model, vm_session, started, ended, day, gpu_seconds, "
               "cost_usd, billed_usd, status, client_tag) VALUES (%s, 'run', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
               (rid, key["id"], aid, model, vm_session, started, ended, day_of(ended), round(secs, 3), _r(cost), _r(billed),
                int(status or 0), str(client_tag or "")[:64]))
    db.commit()
    return {"gpu_seconds": round(secs, 3), "cost_usd": _r(cost), "billed_usd": _r(billed)}


def key_month_spend(db, kid: str, month: Optional[str] = None) -> float:
    ensure_schema(db)
    first, last, _ = _month_bounds(month or month_of(_now()))
    r = _row(db.execute("SELECT COALESCE(SUM(billed_usd), 0) AS s FROM ffc_usage WHERE key_id = %s AND day >= %s "
                        "AND day <= %s", (kid, first, last)).fetchone())
    return _r(r.get("s"), 4)


def account_month_spend(db, aid: str, month: Optional[str] = None) -> float:
    ensure_schema(db)
    first, last, _ = _month_bounds(month or month_of(_now()))
    r = _row(db.execute("SELECT COALESCE(SUM(billed_usd), 0) AS s FROM ffc_usage WHERE account_id = %s AND day >= %s "
                        "AND day <= %s", (aid, first, last)).fetchone())
    return _r(r.get("s"), 4)


def month_cost(db, month: Optional[str] = None) -> float:
    """What Nebius charged this month (all VMs), from the daily cost rows."""
    ensure_schema(db)
    first, last, _ = _month_bounds(month or month_of(_now()))
    r = _row(db.execute("SELECT COALESCE(SUM(cost_usd), 0) AS s FROM ffc_cost_daily WHERE day >= %s AND day <= %s",
                        (first, last)).fetchone())
    return _r(r.get("s"), 6)


def month_storage_cost(db, month: Optional[str] = None) -> float:
    """Parked/boot disk storage USD accrued across VM sessions in ``month`` (UTC)."""
    ensure_schema(db)
    first, last, _ = _month_bounds(month or month_of(_now()))
    t0 = _dt.datetime.fromisoformat(first + "T00:00:00+00:00").timestamp()
    t1 = _dt.datetime.fromisoformat(last + "T23:59:59+00:00").timestamp() + 1.0
    r = _row(db.execute(
        "SELECT COALESCE(SUM(storage_cost_usd), 0) AS s FROM ffc_vm_sessions "
        "WHERE created < %s AND (ended IS NULL OR ended >= %s)",
        (t1, t0),
    ).fetchone())
    return _r(r.get("s"), 6)


def recent_model_activity(db, days: int = 7, now: Optional[float] = None) -> Dict[str, int]:
    """Rolling ``days``-day activity count per model (completed runs + session wakes) for smart parking."""
    ensure_schema(db)
    now = now if now is not None else _now()
    since = now - max(1, int(days)) * 86400.0
    counts: Dict[str, int] = {}
    for r in _rows(db.execute(
        "SELECT model, COUNT(*) AS n FROM ffc_usage WHERE kind = 'run' AND started >= %s GROUP BY model",
        (since,),
    )):
        m = str(r.get("model") or "").strip()
        if m:
            counts[m] = counts.get(m, 0) + int(r.get("n") or 0)
    for r in _rows(db.execute(
        "SELECT models, wake_count FROM ffc_vm_sessions WHERE created >= %s OR ended IS NULL",
        (since,),
    )):
        wakes = int(r.get("wake_count") or 0)
        if wakes <= 0:
            continue
        for m in _j(r.get("models"), []):
            if m:
                counts[m] = counts.get(m, 0) + wakes
    return counts


def usage_rows(db, *, key_id: Optional[str] = None, account_id: Optional[str] = None, first: str = "",
               last: str = "", limit: int = 5000, before: Optional[float] = None) -> List[Dict[str, Any]]:
    ensure_schema(db)
    where, args = ["1 = 1"], []
    for col, val in (("key_id", key_id), ("account_id", account_id)):
        if val:
            where.append(f"{col} = %s")
            args.append(val)
    if first:
        where.append("day >= %s")
        args.append(first)
    if last:
        where.append("day <= %s")
        args.append(last)
    if before:
        where.append("ended < %s")
        args.append(float(before))
    q = f"SELECT * FROM ffc_usage WHERE {' AND '.join(where)} ORDER BY ended DESC LIMIT {int(max(1, min(limit, 50000)))}"  # noqa: S608
    return _rows(db.execute(q, tuple(args)))


def usage_summary(db, *, key_id: Optional[str] = None, account_id: Optional[str] = None, first: str, last: str,
                  group_by: str = "day") -> List[Dict[str, Any]]:
    col = {"day": "day", "model": "model", "tag": "client_tag", "kind": "kind", "key": "key_id",
           "account": "account_id"}.get(group_by)
    if not col:
        raise ValueError("group_by must be day, model, tag, kind, key or account.")
    ensure_schema(db)
    where, args = ["day >= %s", "day <= %s"], [first, last]
    for c, val in (("key_id", key_id), ("account_id", account_id)):
        if val:
            where.append(f"{c} = %s")
            args.append(val)
    q = (f"SELECT {col} AS grp, COUNT(*) AS n, SUM(gpu_seconds) AS gpu_seconds, SUM(cost_usd) AS cost_usd, "  # noqa: S608
         f"SUM(billed_usd) AS billed_usd, SUM(CASE WHEN kind = 'run' THEN 1 ELSE 0 END) AS requests "
         f"FROM ffc_usage WHERE {' AND '.join(where)} GROUP BY {col} ORDER BY {col}")
    out = []
    for r in _rows(db.execute(q, tuple(args))):
        out.append({group_by: r.get("grp") or "", "requests": int(r.get("requests") or 0),
                    "gpu_seconds": _r(r.get("gpu_seconds"), 1), "cost_usd": _r(r.get("cost_usd"), 6),
                    "billed_usd": _r(r.get("billed_usd"), 6)})
    return out


# =========================================================================== alerts
def _alert(db, kind: str, ref: str, period: str, pct: float, message: str) -> None:
    level = max((lv for lv in ALERT_LEVELS if pct >= lv), default=0)
    if not level:
        return
    aid = f"{kind}:{ref}:{period}:{level}"
    if db.execute("SELECT 1 FROM ffc_alerts WHERE id = %s", (aid,)).fetchone():
        return
    db.execute("INSERT INTO ffc_alerts (id, at, kind, ref, period, level, message) VALUES (%s, %s, %s, %s, %s, %s, %s) "
               "ON CONFLICT (id) DO NOTHING RETURNING id",
               (aid, _now(), kind, ref, period, level, message[:300]))
    db.commit()
    logger.warning("FyreFly Cloud alert (%s %%): %s", level, message)
    _notify_admins(db, level, message)


def _notify_admins(db, level: int, message: str) -> None:
    try:
        from .notifications import create_user_notification

        admins = _rows(db.execute("SELECT id FROM users WHERE is_admin = 1 OR system_role = 'admin'"))
        for a in admins[:20]:
            create_user_notification(a["id"], f"FyreFly Cloud: {level} %", message, "warning" if level < 100 else "error")
    except Exception as exc:  # noqa: BLE001 - alerts are also listed in the console
        logger.debug("FyreFly Cloud alert notification skipped: %s", exc)


def check_key_alerts(db, kid: str) -> None:
    from . import fyrefly_keys as fk

    rec = fk.get_key(db, kid)
    if not rec:
        return
    month = month_of(_now())
    if float(rec.get("budget_usd") or 0) > 0:
        pct = 100 * float(rec.get("spent_usd") or 0) / float(rec["budget_usd"])
        _alert(db, "key_total", kid, "total", pct, f'Key "{rec["name"]}" has used {pct:.0f} % of its total budget '
                                                    f'(${float(rec.get("spent_usd") or 0):.2f} of ${float(rec["budget_usd"]):.2f}).')
    if float(rec.get("monthly_budget_usd") or 0) > 0:
        spent = key_month_spend(db, kid, month)
        pct = 100 * spent / float(rec["monthly_budget_usd"])
        _alert(db, "key_month", kid, month, pct, f'Key "{rec["name"]}" has used {pct:.0f} % of its budget for {month} '
                                                 f'(${spent:.2f} of ${float(rec["monthly_budget_usd"]):.2f}).')
    acc = get_account(db, rec.get("account_id") or DEFAULT_ACCOUNT) or {}
    if float(acc.get("monthly_budget_usd") or 0) > 0:
        spent = account_month_spend(db, acc["id"], month)
        pct = 100 * spent / float(acc["monthly_budget_usd"])
        _alert(db, "account_month", acc["id"], month, pct, f'Account "{acc["name"]}" has used {pct:.0f} % of its '
                                                          f'budget for {month} (${spent:.2f} of ${float(acc["monthly_budget_usd"]):.2f}).')


def check_cap_alerts(db, spend_today: float, daily_cap: float, monthly_cap: float) -> None:
    ensure_schema(db)
    now = _now()
    if daily_cap > 0:
        _alert(db, "daily_cap", "pool", day_of(now), 100 * spend_today / daily_cap,
               f"The GPU pool has spent ${spend_today:.2f} of its ${daily_cap:.2f} daily cap.")
    if monthly_cap > 0:
        m = month_cost(db)
        _alert(db, "monthly_cap", "pool", month_of(now), 100 * m / monthly_cap,
               f"The GPU pool has spent ${m:.2f} of its ${monthly_cap:.2f} monthly cap.")


def alerts(db, include_acked: bool = False, limit: int = 100) -> List[Dict[str, Any]]:
    ensure_schema(db)
    q = "SELECT * FROM ffc_alerts" + ("" if include_acked else " WHERE acked IS NULL") + " ORDER BY at DESC"
    return _rows(db.execute(q + f" LIMIT {int(limit)}"))  # noqa: S608


def ack_alert(db, aid: str) -> None:
    ensure_schema(db)
    db.execute("UPDATE ffc_alerts SET acked = %s WHERE id = %s AND acked IS NULL", (_now(), aid))
    db.commit()


# =========================================================================== reports for the console
def _sum_by(rows: Iterable[Dict[str, Any]], key: str) -> List[Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        k = str(r.get(key) or "")
        o = out.setdefault(k, {key: k, "requests": 0, "gpu_seconds": 0.0, "cost_usd": 0.0, "overhead_usd": 0.0,
                               "billed_usd": 0.0})
        if r.get("kind") == "run":
            o["requests"] += 1
            o["gpu_seconds"] += float(r.get("gpu_seconds") or 0)
            o["cost_usd"] += float(r.get("cost_usd") or 0)
        else:
            o["overhead_usd"] += float(r.get("cost_usd") or 0)
        o["billed_usd"] += float(r.get("billed_usd") or 0)
    res = sorted(out.values(), key=lambda o: -o["billed_usd"])
    for o in res:
        for f in ("gpu_seconds", "cost_usd", "overhead_usd", "billed_usd"):
            o[f] = round(o[f], 4)
    return res


def cost_report(db, month: Optional[str] = None, *, monthly_cap: float = 0.0, reconcile: Optional[Dict] = None,
                live_vms: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Everything the console's Costs view shows for one month."""
    from . import fyrefly_keys as fk

    ensure_schema(db)
    month = valid_month(month or month_of(_now()))
    first, last, ndays = _month_bounds(month)
    now = _now()
    daily = {r["day"]: _r(r["s"], 4) for r in _rows(db.execute(
        "SELECT day, SUM(cost_usd) AS s FROM ffc_cost_daily WHERE day >= %s AND day <= %s GROUP BY day", (first, last)))}
    usage = usage_rows(db, first=first, last=last, limit=50000)
    billed_daily: Dict[str, float] = {}
    for u in usage:
        billed_daily[u["day"]] = billed_daily.get(u["day"], 0.0) + float(u.get("billed_usd") or 0)
    cost = round(sum(daily.values()), 4)
    run_cost = round(sum(float(u.get("cost_usd") or 0) for u in usage if u["kind"] == "run"), 4)
    allocated = round(sum(float(u.get("cost_usd") or 0) for u in usage if u["kind"] == "overhead"), 4)
    billed = round(sum(float(u.get("billed_usd") or 0) for u in usage), 4)
    sessions = _rows(db.execute("SELECT * FROM ffc_vm_sessions WHERE created <= %s AND (ended IS NULL OR ended >= %s) "
                                "ORDER BY created DESC",
                                (_dt.datetime.fromisoformat(last + "T23:59:59+00:00").timestamp(),
                                 _dt.datetime.fromisoformat(first + "T00:00:00+00:00").timestamp())))
    open_cost = round(sum(float(s.get("cost_usd") or 0) for s in sessions if s.get("ended") is None), 4)
    phases: Dict[str, float] = {p: 0.0 for p in PHASES}
    for s in sessions:
        ph = _j(s.get("phases"), {})
        for p in PHASES:
            phases[p] += float(ph.get(p) or 0)
        s["phases"] = ph
        s["models"] = _j(s.get("models"), [])
        s["duration_s"] = round((s.get("ended") or now) - float(s.get("created") or now), 1)
        if s.get("ready_at"):
            s["cold_start_s"] = round(float(s["ready_at"]) - float(s.get("created") or 0), 1)
    # forecast: average per elapsed day of this month × days in month (only for the current month)
    cur = month_of(now) == month
    elapsed_days = (int(day_of(now)[8:10]) - 1 + (now % 86400) / 86400) if cur else ndays
    forecast = round(cost / elapsed_days * ndays, 2) if cur and elapsed_days > 0.25 else cost
    key_names = {k["id"]: k["name"] for k in fk.all_keys(db)}
    acc_names = {a["id"]: a["name"] for a in accounts(db)}
    by_key = _sum_by(usage, "key_id")
    for o in by_key:
        o["name"] = key_names.get(o["key_id"], o["key_id"])
    by_account = _sum_by(usage, "account_id")
    for o in by_account:
        o["name"] = acc_names.get(o["account_id"], o["account_id"])
    gpu_rows: Dict[str, Dict[str, Any]] = {}
    for s in sessions:
        k = f'{s.get("gpu")} · {s.get("region")}'
        g = gpu_rows.setdefault(k, {"gpu_region": k, "vms": 0, "hours": 0.0, "cost_usd": 0.0})
        g["vms"] += 1
        g["hours"] += s["duration_s"] / 3600
        g["cost_usd"] += float(s.get("cost_usd") or 0)
    rec = dict(reconcile or {})
    if rec.get("nebius_billed_usd") is not None:
        rec["delta_usd"] = round(float(rec["nebius_billed_usd"]) - cost, 2)
    storage_cost = round(sum(float(s.get("storage_cost_usd") or 0) for s in sessions), 4)
    total_wakes = sum(int(s.get("wake_count") or 0) for s in sessions)
    return {
        "month": month, "days_in_month": ndays, "current": cur,
        "totals": {"cost_usd": cost, "storage_cost_usd": storage_cost, "wakes": total_wakes,
                   "request_cost_usd": run_cost, "overhead_usd": round(max(0.0, cost - run_cost), 4),
                   "overhead_allocated_usd": allocated, "overhead_open_usd": open_cost,
                   "overhead_unallocated_usd": round(max(0.0, cost - run_cost - allocated - open_cost), 4),
                   "billed_usd": billed, "margin_usd": round(billed - cost, 4),
                   "requests": sum(1 for u in usage if u["kind"] == "run"),
                   "gpu_hours": round(sum(s["duration_s"] for s in sessions) / 3600, 2),
                   "forecast_usd": forecast, "monthly_cap_usd": monthly_cap},
        "daily": [{"day": d, "cost_usd": daily.get(d, 0.0), "billed_usd": round(billed_daily.get(d, 0.0), 4)}
                  for d in _days(first, last) if d <= day_of(now)],
        "phases_s": {p: round(v, 1) for p, v in phases.items()},
        "by_account": by_account, "by_key": by_key, "by_model": _sum_by([u for u in usage if u["kind"] == "run"], "model"),
        "by_gpu": sorted(({**g, "hours": round(g["hours"], 2), "cost_usd": round(g["cost_usd"], 4)}
                          for g in gpu_rows.values()), key=lambda g: -g["cost_usd"]),
        "sessions": sessions[:200], "live_vms": live_vms or [], "reconcile": rec,
    }


def _days(first: str, last: str) -> List[str]:
    d0, d1 = _dt.date.fromisoformat(first), _dt.date.fromisoformat(last)
    return [(d0 + _dt.timedelta(days=i)).isoformat() for i in range((d1 - d0).days + 1)]


def usage_csv(db, month: str) -> str:
    from . import fyrefly_keys as fk

    first, last, _ = _month_bounds(valid_month(month))
    names = {k["id"]: k["name"] for k in fk.all_keys(db)}
    acc = {a["id"]: a["name"] for a in accounts(db)}
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["ended_utc", "kind", "request_id", "account", "key", "key_id", "model", "vm", "gpu_seconds",
                "cost_usd", "billed_usd", "status", "client_tag"])
    for u in sorted(usage_rows(db, first=first, last=last, limit=50000), key=lambda u: u.get("ended") or 0):
        w.writerow([_dt.datetime.fromtimestamp(float(u.get("ended") or 0), _dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
                    u["kind"], u["id"], acc.get(u.get("account_id"), u.get("account_id")), names.get(u.get("key_id"), ""),
                    u.get("key_id"), u.get("model"), u.get("vm_session"), u.get("gpu_seconds"), u.get("cost_usd"),
                    u.get("billed_usd"), u.get("status"), _csv_safe(u.get("client_tag"))])
    return buf.getvalue()


def _csv_safe(v: Any) -> str:
    s = str(v or "")
    return "'" + s if s[:1] in ("=", "+", "-", "@") else s


def cold_start_estimate(db, model: str) -> Optional[float]:
    """Median seconds from renting to ready for VMs that served this model (None without history)."""
    ensure_schema(db)
    vals = sorted(float(s["ready_at"]) - float(s["created"]) for s in _rows(db.execute(
        "SELECT created, ready_at, models FROM ffc_vm_sessions WHERE ready_at IS NOT NULL ORDER BY created DESC LIMIT 50"))
        if model in _j(s.get("models"), []))
    return round(vals[len(vals) // 2], 0) if vals else None


def ttfr_stats(db, days: int = 30) -> Dict[str, Any]:
    """Time to first response per model over the last ``days``: how long each phase of a cold start took (median),
    and the time from renting the GPU to the first answered request."""
    ensure_schema(db)
    since = _now() - days * 86400
    sessions = _rows(db.execute("SELECT id, models, created, ready_at, phases, gpu, region FROM ffc_vm_sessions "
                                "WHERE created >= %s ORDER BY created DESC LIMIT 500", (since,)))
    first = {r["vm_session"]: float(r["t"]) for r in _rows(db.execute(
        "SELECT vm_session, MIN(ended) AS t FROM ffc_usage WHERE kind = 'run' AND started >= %s GROUP BY vm_session",
        (since,))) if r.get("vm_session")}

    def med(vals):
        vals = sorted(v for v in vals if v is not None)
        return round(vals[len(vals) // 2], 1) if vals else None

    per: Dict[str, Dict[str, List[float]]] = {}
    recent = []
    for s in sessions:
        ph = _j(s.get("phases"), {})
        created = float(s.get("created") or 0)
        ready = float(s["ready_at"]) - created if s.get("ready_at") else None
        resp = first[s["id"]] - created if s["id"] in first else None
        models = _j(s.get("models"), [])
        key = models[0] if models else "?"
        d = per.setdefault(key, {"booting": [], "setting_up": [], "deploying": [], "ready": [], "first_response": []})
        for p in ("booting", "setting_up", "deploying"):
            if ph.get(p):
                d[p].append(float(ph[p]))
        if ready is not None:
            d["ready"].append(ready)
        if resp is not None:
            d["first_response"].append(resp)
        if len(recent) < 30:
            recent.append({"id": s["id"], "model": key, "gpu": s.get("gpu"), "region": s.get("region"), "created": created,
                           "booting_s": ph.get("booting"), "setting_up_s": ph.get("setting_up"),
                           "deploying_s": ph.get("deploying"), "ready_s": ready, "first_response_s": resp})
    models = [{"model": m, "cold_starts": len(v["ready"]) or len(v["booting"]),
               **{f"{k}_s": med(vals) for k, vals in v.items()}} for m, v in per.items()]
    models.sort(key=lambda r: -(r["cold_starts"] or 0))
    return {"days": days, "models": models, "recent": recent}
