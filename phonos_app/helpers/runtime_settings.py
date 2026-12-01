"""Admin-editable network/access settings that persist in ``lab_settings``.

Values saved from the Server Settings hub (Network & Access tab) are stored in
the ``lab_settings`` table and applied on top of the environment defaults at
startup and whenever an admin saves them, so they survive restarts.
"""
from __future__ import annotations

import ipaddress
import logging
import os
from typing import Any, Dict, Iterable

logger = logging.getLogger(__name__)

_TRUE = ("1", "true", "yes", "on")

# lab_settings key -> (environment variable, kind)
NETWORK_SETTINGS = {
    "allow_public_signup": ("ALLOW_PUBLIC_SIGNUP", "bool"),
    "localnet_only": ("PHONOS_LOCALNET_ONLY", "bool"),
    "trust_proxy": ("PHONOS_TRUST_PROXY", "bool"),
    "localnet_allow": ("PHONOS_LOCALNET_ALLOW", "list"),
}


def _as_bool(value: Any) -> bool:
    return str(value).strip().lower() in _TRUE


def normalize_allow_list(value: Any) -> str:
    """Return a clean comma-separated list of IPs / CIDR networks (invalid entries dropped)."""
    if isinstance(value, (list, tuple)):
        raw: Iterable[str] = (str(v) for v in value)
    else:
        raw = str(value or "").replace("\n", ",").split(",")
    out = []
    for item in raw:
        item = item.strip()
        if not item:
            continue
        try:
            if "/" in item:
                ipaddress.ip_network(item, strict=False)
            else:
                ipaddress.ip_address(item)
        except ValueError:
            continue
        if item not in out:
            out.append(item)
    return ",".join(out)


def _config_classes():
    """All loaded Config classes (``config`` may be a separate module object from ``production.config``)."""
    import sys

    from production.config import Config as _Cfg

    seen = [_Cfg]
    for name in ("config", "production.config"):
        mod = sys.modules.get(name)
        cfg = getattr(mod, "Config", None) if mod else None
        if cfg is not None and cfg not in seen:
            seen.append(cfg)
    return seen


def current_network_settings() -> Dict[str, Any]:
    """Effective values currently in force in this process."""
    Config = _config_classes()[0]

    return {
        "allow_public_signup": bool(getattr(Config, "ALLOW_PUBLIC_SIGNUP", False)),
        "localnet_only": bool(getattr(Config, "LOCALNET_ONLY", False)),
        "trust_proxy": bool(getattr(Config, "TRUST_PROXY", False)),
        "localnet_allow": os.environ.get("PHONOS_LOCALNET_ALLOW", ""),
    }


def bind_info(db=None) -> Dict[str, Any]:
    """How this process is bound, what is saved, and whether a restart would change it."""
    from .lab_accounts import get_lab_setting

    host = os.environ.get("PHONOS_BIND_HOST_EFFECTIVE", "")
    source = os.environ.get("PHONOS_BIND_SOURCE", "")
    exposed = host not in ("127.0.0.1", "::1", "localhost") if host else True
    saved_raw = get_lab_setting(db, "expose_lan", "") if db is not None else ""
    saved = exposed if saved_raw == "" else saved_raw == "1"
    locked = source in ("command line", "environment") or not host
    return {
        "host": host or None,
        "source": source or "external server",
        "exposed": exposed,
        "saved_expose_lan": saved,
        "locked": locked,
        "restart_required": (not locked) and saved != exposed,
    }


def apply_network_setting(key: str, value: Any) -> Any:
    """Apply one setting to the running process (Config + environment). Returns the normalized value."""
    env_var, kind = NETWORK_SETTINGS[key]
    if kind == "bool":
        val = _as_bool(value)
        os.environ[env_var] = "1" if val else "0"
        attr = {"allow_public_signup": "ALLOW_PUBLIC_SIGNUP", "localnet_only": "LOCALNET_ONLY",
                "trust_proxy": "TRUST_PROXY"}[key]
        for cfg in _config_classes():
            setattr(cfg, attr, val)
        return val
    val = normalize_allow_list(value)
    os.environ[env_var] = val
    return val


def save_network_settings(db, data: Dict[str, Any]) -> Dict[str, Any]:
    """Persist and apply any recognised network keys present in ``data``."""
    from .lab_accounts import set_lab_setting

    if "expose_lan" in data:
        # Changes the listening address, so it takes effect on the next restart.
        set_lab_setting(db, "expose_lan", "1" if _as_bool(data["expose_lan"]) else "0")
    for key, (_env, kind) in NETWORK_SETTINGS.items():
        if key not in data:
            continue
        val = apply_network_setting(key, data[key])
        set_lab_setting(db, key, ("1" if val else "0") if kind == "bool" else val)
    return current_network_settings()


def load_network_settings(db) -> Dict[str, Any]:
    """Apply persisted lab_settings over env defaults (call once at startup inside an app context)."""
    from .lab_accounts import ensure_lab_accounts_schema

    try:
        ensure_lab_accounts_schema(db)
        rows = db.execute("SELECT setting_key, setting_value FROM lab_settings").fetchall()
    except Exception as exc:  # noqa: BLE001 - never block startup on settings
        logger.debug("load_network_settings skipped: %s", exc)
        return current_network_settings()
    stored = {}
    for row in rows or []:
        try:
            k, v = (row["setting_key"], row["setting_value"]) if hasattr(row, "keys") else (row[0], row[1])
        except Exception:  # noqa: BLE001
            continue
        stored[str(k)] = v
    for key, (env_var, _kind) in NETWORK_SETTINGS.items():
        if key in stored and stored[key] is not None:
            apply_network_setting(key, stored[key])
        elif env_var in os.environ:
            # Config may have been built before the launcher set its defaults: apply them now.
            apply_network_setting(key, os.environ[env_var])
    return current_network_settings()


def localnet_allowed(remote: str) -> bool:
    """True when ``remote`` is loopback/private/link-local or listed in PHONOS_LOCALNET_ALLOW."""
    try:
        addr = ipaddress.ip_address(remote)
    except ValueError:
        return False
    if addr.is_loopback or addr.is_private or addr.is_link_local:
        return True
    for item in os.environ.get("PHONOS_LOCALNET_ALLOW", "").split(","):
        item = item.strip()
        if not item:
            continue
        try:
            if "/" in item:
                if addr in ipaddress.ip_network(item, strict=False):
                    return True
            elif addr == ipaddress.ip_address(item):
                return True
        except ValueError:
            continue
    return False


def is_loopback(remote: str) -> bool:
    try:
        return ipaddress.ip_address((remote or "").strip()).is_loopback
    except ValueError:
        return False


__all__ = [
    "NETWORK_SETTINGS",
    "apply_network_setting",
    "bind_info",
    "current_network_settings",
    "is_loopback",
    "load_network_settings",
    "localnet_allowed",
    "normalize_allow_list",
    "save_network_settings",
]
