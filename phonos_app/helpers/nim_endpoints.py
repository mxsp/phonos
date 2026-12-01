"""Resolve NVIDIA NIM endpoint URLs for built-in models (cloud or self-hosted).

Order (first match wins):
  1. The explicit environment variable for that URL (e.g. ``BOLTZ2_API_URL``)
  2. A per-model override saved in Server Settings → Endpoints
     (``phonos_model_endpoint_overrides``)
  3. The instance NVIDIA NIM base URL (Server Settings → API Keys). When it differs
     from the cloud default ``https://health.api.nvidia.com/v1``, the cloud prefix
     is swapped, e.g. ``http://gpu-box:8000`` + ``/biology/mit/boltz2/predict``.
  4. The built-in cloud default

Resolved once at import time (routes and standalone workers alike), so changes
apply after a server restart (Server Settings has a restart button).
"""
from __future__ import annotations

import logging
import os
from typing import Dict, Iterable, Optional, Tuple

logger = logging.getLogger(__name__)

CLOUD_BASE = "https://health.api.nvidia.com/v1"

_cache: Optional[Tuple[Dict[str, str], str]] = None


def _query(sql: str, params: tuple = ()):  # pragma: no cover - thin DB shim
    url = (os.environ.get("DATABASE_URL") or "").strip()
    if not url:
        return []
    if url.startswith("sqlite:"):
        import sqlite3

        conn = sqlite3.connect(url.split("sqlite:///", 1)[-1], timeout=5)
        try:
            return conn.execute(sql.replace("%s", "?"), params).fetchall()
        finally:
            conn.close()
    import psycopg2

    conn = psycopg2.connect(url, connect_timeout=5)
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall()
    finally:
        conn.close()


def _load() -> Tuple[Dict[str, str], str]:
    global _cache
    if _cache is not None:
        return _cache
    overrides: Dict[str, str] = {}
    base = ""
    try:
        for model_id, url in _query("SELECT model_id, endpoint_url FROM phonos_model_endpoint_overrides"):
            if model_id and url:
                overrides[str(model_id)] = str(url).strip()
    except Exception as exc:  # noqa: BLE001 - table may not exist yet
        logger.debug("NIM overrides unavailable: %s", exc)
    try:
        rows = _query("SELECT base_url FROM phonos_model_providers WHERE provider_id = %s", ("nvidia-nim",))
        if rows and rows[0][0]:
            base = str(rows[0][0]).strip().rstrip("/")
    except Exception as exc:  # noqa: BLE001
        logger.debug("NIM base URL unavailable: %s", exc)
    _cache = (overrides, base)
    return _cache


def reset_cache() -> None:
    global _cache
    _cache = None


def nim_url(model_ids: Iterable[str] | str, env_var: str, default: str) -> str:
    """Return the effective URL for a built-in NIM model (see module docstring)."""
    explicit = (os.environ.get(env_var) or "").strip() if env_var else ""
    if explicit:
        return explicit
    ids = [model_ids] if isinstance(model_ids, str) else list(model_ids)
    overrides, base = _load()
    for mid in ids:
        if overrides.get(mid):
            return overrides[mid]
    if base and base != CLOUD_BASE and default.startswith(CLOUD_BASE):
        return base + default[len(CLOUD_BASE):]
    return default
