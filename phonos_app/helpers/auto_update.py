"""Scheduled automatic updates (Server Settings -> Updates & Instance).

Pull-based on purpose: a Phonos server on an intranet cannot be reached by GitHub, so
it checks the configured repository's latest release itself. Modes: ``off`` (default),
``notify`` (check and report) and ``auto`` (install at the chosen hour, then restart).
Installation goes through ``updater.apply_update`` (release tags only, verified).
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime
from typing import Any, Dict, Optional

from . import updater
from .lab_accounts import get_lab_setting, record_account_audit, set_lab_setting

logger = logging.getLogger(__name__)

MODES = ("off", "notify", "auto")
DEFAULT_HOUR = 3


def get_settings(db) -> Dict[str, Any]:
    mode = get_lab_setting(db, "update_mode", "off")
    try:
        hour = int(get_lab_setting(db, "update_hour", str(DEFAULT_HOUR)))
    except ValueError:
        hour = DEFAULT_HOUR
    prerelease = str(get_lab_setting(db, "update_prerelease", "0")).strip().lower() in (
        "1", "true", "yes", "on",
    )
    try:
        last = json.loads(get_lab_setting(db, "update_last_run", "") or "{}")
    except ValueError:
        last = {}
    return {
        "mode": mode if mode in MODES else "off",
        "hour": hour % 24,
        "prerelease": prerelease,
        "last_run": last,
    }


def save_settings(db, data: Dict[str, Any]) -> None:
    """Persist ``update_mode`` / ``update_hour`` / ``update_prerelease`` if present."""
    if "update_mode" in data:
        if data["update_mode"] not in MODES:
            raise ValueError("Update mode must be off, notify or auto.")
        set_lab_setting(db, "update_mode", data["update_mode"])
    if "update_hour" in data:
        hour = int(data["update_hour"])
        if not 0 <= hour <= 23:
            raise ValueError("Update hour must be between 0 and 23.")
        set_lab_setting(db, "update_hour", str(hour))
    if "update_prerelease" in data:
        raw = data["update_prerelease"]
        if isinstance(raw, str):
            enabled = raw.strip().lower() in ("1", "true", "yes", "on")
        else:
            enabled = bool(raw)
        set_lab_setting(db, "update_prerelease", "1" if enabled else "0")


def is_due(mode: str, hour: int, now: datetime, last_run: Dict[str, Any]) -> bool:
    """At most one run per day, during the chosen hour (server local time)."""
    if mode not in ("notify", "auto") or now.hour != hour:
        return False
    return str(last_run.get("at", ""))[:10] != now.date().isoformat()


def run_if_due(db, now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
    now = now or datetime.now()
    cfg = get_settings(db)
    if not is_due(cfg["mode"], cfg["hour"], now, cfg["last_run"]):
        return None
    result: Dict[str, Any] = {"at": now.isoformat(timespec="seconds"), "mode": cfg["mode"]}
    # Record the attempt first, so a failing update is not retried in a loop.
    set_lab_setting(db, "update_last_run", json.dumps(result))
    db.commit()
    try:
        status = updater.check_for_update(force=True, include_prerelease=cfg["prerelease"])
        result["available"] = status.latest_tag if status.update_available else None
        if status.error:
            result["detail"] = status.error
        elif not status.update_available:
            result["detail"] = "Up to date."
        elif cfg["mode"] == "notify":
            result["detail"] = f"Update {status.latest_tag} is available."
        else:
            applied = updater.apply_update(auto_restart=True, include_prerelease=cfg["prerelease"])
            result.update(installed=applied.ok, detail=applied.detail)
            record_account_audit(db, actor="auto-update", action="system_update", target_user_id=None,
                                 detail=applied.to_dict())
    except Exception as exc:  # noqa: BLE001 - report it in the UI, keep serving
        logger.error("Automatic update failed: %s", exc, exc_info=True)
        result.update(installed=False, detail=f"Update failed: {exc}"[:400])
    set_lab_setting(db, "update_last_run", json.dumps(result))
    db.commit()
    return result


def scheduled_tick(app) -> None:
    """Scheduler entry point: only the launcher-managed production instance updates itself."""
    from . import restart

    if os.environ.get("PHONOS_MODE") != "production" or not restart.can_restart():
        return
    from .database import get_db

    with app.app_context():
        run_if_due(get_db())
