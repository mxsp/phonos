"""Re-export of the standalone resolver (``production/nim_endpoints.py``).

The logic lives under ``production/`` so worker processes can use it without
importing ``phonos_app`` (which boots the whole Flask application).
"""
import logging
from typing import Dict, Iterable, Tuple

from production.nim_endpoints import (  # noqa: F401
    CLOUD_BASE,
    HOSTED_READ_TIMEOUT,
    auth_headers,
    get_job_context,
    hosted_wait_headers,
    is_loopback_url,
    is_nvidia_url,
    job_context_headers,
    key_missing,
    nim_url,
    post_read_timeout,
    reset_cache,
    resolve_url,
    set_job_context,
    upstream_key,
)

logger = logging.getLogger(__name__)


def _row_pair(row) -> tuple:
    return (row["model_id"], row["endpoint_url"]) if hasattr(row, "keys") else (row[0], row[1])


def _current_state() -> Tuple[Dict[str, str], str]:
    """The saved endpoint overrides and NVIDIA NIM base URL as they are in the database right now.

    Inside a request they are read through the request's own connection, so a change made in Server Settings
    (on any server process) is seen by the next request. Elsewhere the shared loader is re-read.
    """
    try:
        from flask import has_app_context

        if has_app_context():
            from .database import get_db
            from .model_providers import ensure_provider_schema

            db = get_db()
            try:
                ensure_provider_schema(db)
                overrides = {}
                for row in db.execute("SELECT model_id, endpoint_url FROM phonos_model_endpoint_overrides").fetchall():
                    model_id, url = _row_pair(row)
                    if model_id and url:
                        overrides[str(model_id)] = str(url).strip()
                base = ""
                prow = db.execute("SELECT base_url FROM phonos_model_providers WHERE provider_id = %s",
                                  ("nvidia-nim",)).fetchone()
                if prow:
                    base = str((prow["base_url"] if hasattr(prow, "keys") else prow[0]) or "").strip().rstrip("/")
                return overrides, base
            except Exception:  # noqa: BLE001 - keep the request's connection usable for the handler
                try:
                    db.rollback()
                except Exception:  # noqa: BLE001
                    pass
                raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not read the endpoint settings from the database (%s); using the shared loader.", exc)
    from production.nim_endpoints import _load

    reset_cache()
    return _load()


def live_nim_url(model_ids: Iterable[str] | str, env_var: str, default: str) -> str:
    """Endpoint URL as configured *now*: env var, then Server Settings override, NIM base URL, cloud default.

    ``nim_url`` resolves once and caches, which suits a worker process that starts with its settings. The
    direct-run routes live for days, so a handler calls this once per request instead: deploying or removing a
    self-hosted model applies at the next request without a restart. Call it once per request and reuse the
    result for the key check, the auth header and the POST, so those three can never disagree (the NVIDIA key
    must only ever go to nvidia.com).
    """
    overrides, base = _current_state()
    return resolve_url(model_ids, env_var, default, overrides, base)
