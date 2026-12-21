"""One-time "What's new" notice, remembered per client IP.

Only a salted SHA-256 of the IP is stored (never the address itself), in
``<PHONOS_DATA_DIR>/release_notice_seen.json``, keyed by release id so a new
release shows the notice once more.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
from pathlib import Path

_LOCK = threading.Lock()
_MAX_PER_RELEASE = 50000


def _path() -> Path:
    return Path(os.environ.get("PHONOS_DATA_DIR") or ".data") / "release_notice_seen.json"


def _salt() -> str:
    # Reuse the instance secret if present so hashes are not reversible by a lookup table.
    try:
        from config import Config
        return str(getattr(Config, "SECRET_KEY", "") or "phonos")
    except Exception:  # noqa: BLE001
        return "phonos"


def client_ip(request, trust_proxy: bool = False) -> str:
    """Peer address; forwarded headers are honoured only from a trusted proxy.

    A peer on loopback is our own tunnel/reverse proxy (cloudflared, nginx), so its
    CF-Connecting-IP / X-Forwarded-For is trusted even without PHONOS_TRUST_PROXY.
    """
    peer = (request.remote_addr or "").strip()
    if trust_proxy or peer in ("127.0.0.1", "::1"):
        cf = (request.headers.get("CF-Connecting-IP") or "").strip()
        if cf:
            return cf
        xff = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
        if xff:
            return xff
    return (request.remote_addr or "").strip()


def _digest(ip: str) -> str:
    return hashlib.sha256(f"{_salt()}|{ip}".encode()).hexdigest()[:32]


def should_show_and_mark(release: str, ip: str) -> bool:
    """True the first time this IP sees ``release``; remembers it atomically."""
    if not ip:
        return False
    key = _digest(ip)
    path = _path()
    with _LOCK:
        try:
            data = json.loads(path.read_text("utf-8"))
            if not isinstance(data, dict):
                data = {}
        except Exception:  # noqa: BLE001
            data = {}
        seen = data.get(release)
        if not isinstance(seen, list):
            seen = []
        if key in seen:
            return False
        seen.append(key)
        data = {release: seen[-_MAX_PER_RELEASE:]}  # older releases are dropped
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data), "utf-8")
            os.replace(tmp, path)
        except OSError:
            return False  # cannot persist: do not nag on every visit
    return True
