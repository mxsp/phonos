"""Instance-wide usage limits (Server Settings -> Updates & Instance -> Usage & limits).

* **Credits** are a billing concept. On a self-hosted lab (no Stripe key) they only get in
  the way, so they are off by default there: jobs are neither checked nor charged, and the
  UI hides every credit counter. An admin can switch them on (or off) explicitly; the
  ``PHONOS_CREDITS_ENABLED`` environment variable sets the default when no admin choice is
  stored.
* **Storage limit**: admins set the default quota for new accounts (and can apply it to
  every existing account), and can override it per user in the account editor.
"""
from __future__ import annotations

import os
from typing import Any, Dict, Optional

from .lab_accounts import get_lab_setting, set_lab_setting

GB = 1024 ** 3
MIN_STORAGE_GB = 0.1
MAX_STORAGE_GB = 100 * 1024  # 100 TB

_TRUE = ("1", "true", "yes", "on")
_FALSE = ("0", "false", "no", "off")


def _config():
    try:
        from config import Config  # production/config.py on PYTHONPATH
    except ImportError:  # pragma: no cover - alternate layout
        from production.config import Config
    return Config


def _stripe_configured() -> bool:
    return bool(getattr(_config(), "STRIPE_SECRET_KEY", None) or os.environ.get("STRIPE_SECRET_KEY"))


def credits_default() -> bool:
    """Credits default when no admin choice is stored.

    ``PHONOS_CREDITS_ENABLED`` wins if set; otherwise credits are off on a local lab
    (``LOCAL_LAB_MODE``, the self-hosted default) and on for hosted instances.
    """
    env = (os.environ.get("PHONOS_CREDITS_ENABLED") or "").strip().lower()
    if env in _TRUE:
        return True
    if env in _FALSE:
        return False
    return not bool(getattr(_config(), "LOCAL_LAB_MODE", True))


def credits_enabled(db=None) -> bool:
    """True when credits are checked and charged on this instance."""
    if db is None:
        try:
            from .database import get_db
            db = get_db()
        except Exception:
            return credits_default()
    try:
        stored = (get_lab_setting(db, "credits_enabled", "") or "").strip().lower()
    except Exception:
        stored = ""
    if stored in _TRUE:
        return True
    if stored in _FALSE:
        return False
    return credits_default()


def has_enough_credits(db, available: Any, cost: Any) -> bool:
    """Credit check that always passes while credits are disabled."""
    if not credits_enabled(db):
        return True
    try:
        return int(available or 0) >= int(cost or 0)
    except (TypeError, ValueError):
        return False


def charge_credits(db, user_id: Any, amount: Any) -> None:
    """Deduct credits from a user; a no-op while credits are disabled."""
    if not credits_enabled(db):
        return
    db.execute("UPDATE users SET credits = credits - %s WHERE id = %s", (amount, user_id))


def default_storage_quota(db) -> int:
    """Default storage quota (bytes) for new accounts."""
    raw = get_lab_setting(db, "default_storage_quota_bytes", "")
    try:
        value = int(raw)
        if value > 0:
            return value
    except (TypeError, ValueError):
        pass
    try:
        from database import DEFAULT_STORAGE_QUOTA  # production/database.py
    except ImportError:  # pragma: no cover
        from production.database import DEFAULT_STORAGE_QUOTA
    return int(DEFAULT_STORAGE_QUOTA)


def gb_to_bytes(value: Any) -> int:
    """Validate a GB value from the UI and convert it to bytes. Raises ``ValueError``."""
    try:
        gb = float(value)
    except (TypeError, ValueError):
        raise ValueError("Storage limit must be a number of GB.")
    if not (MIN_STORAGE_GB <= gb <= MAX_STORAGE_GB):
        raise ValueError(f"Storage limit must be between {MIN_STORAGE_GB} GB and {MAX_STORAGE_GB} GB.")
    return int(round(gb * GB))


def get_usage_settings(db) -> Dict[str, Any]:
    stored = (get_lab_setting(db, "credits_enabled", "") or "").strip().lower()
    quota = default_storage_quota(db)
    return {
        "credits_enabled": credits_enabled(db),
        "credits_source": "admin" if stored in _TRUE + _FALSE else "default",
        "stripe_configured": _stripe_configured(),
        "default_storage_quota_bytes": quota,
        "default_storage_quota_gb": round(quota / GB, 2),
    }


def save_usage_settings(db, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Persist ``credits_enabled`` / ``default_storage_gb`` / ``apply_storage_to_all`` if present.

    Returns a dict of what changed, or ``None``. Raises ``ValueError`` on bad input.
    """
    changed: Dict[str, Any] = {}
    if "credits_enabled" in data:
        enabled = bool(data["credits_enabled"])
        set_lab_setting(db, "credits_enabled", "1" if enabled else "0")
        changed["credits_enabled"] = enabled
    if "default_storage_gb" in data:
        quota = gb_to_bytes(data["default_storage_gb"])
        set_lab_setting(db, "default_storage_quota_bytes", str(quota))
        changed["default_storage_quota_bytes"] = quota
        if data.get("apply_storage_to_all"):
            db.execute("UPDATE users SET storage_quota = %s", (quota,))
            changed["applied_to_all"] = True
    return changed or None
