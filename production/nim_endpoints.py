"""Resolve NVIDIA NIM endpoint URLs for built-in models (cloud or self-hosted).

Order (first match wins):
  1. The explicit environment variable for that URL (e.g. ``BOLTZ2_API_URL``)
  2. A per-model override saved in Server Settings → Endpoints
     (``phonos_model_endpoint_overrides``)
  3. The instance NVIDIA NIM base URL (Server Settings → API Keys). When it differs
     from the cloud default ``https://health.api.nvidia.com/v1``, the cloud prefix
     is swapped, e.g. ``http://gpu-box:8000`` + ``/biology/mit/boltz2/predict``.
  4. The built-in cloud default

``nim_url`` resolves once at import time, which is what a standalone worker process wants: its changes apply
after the worker restarts. The web server's direct-run routes call ``live_nim_url`` (phonos_app/helpers/
nim_endpoints.py) once per request instead, and the in-process job runner reloads the worker module per job,
so for those a change applies at once.
"""
from __future__ import annotations

import logging
import os
import threading
import time
import uuid
from typing import Any, Dict, Iterable, Optional, Tuple
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

CLOUD_BASE = "https://health.api.nvidia.com/v1"

_cache: Optional[Tuple[Dict[str, str], str]] = None
_thread_state = threading.local()


def _mirror_thread_state(attr: str, value: Any) -> None:
    """Keep thread-local state in sync if loaded as both ``nim_endpoints`` and ``production.nim_endpoints``."""
    import sys

    setattr(_thread_state, attr, value)
    for mod_name in ("nim_endpoints", "production.nim_endpoints"):
        other = sys.modules.get(mod_name)
        ts = getattr(other, "_thread_state", None) if other is not None else None
        if ts is not None and ts is not _thread_state:
            setattr(ts, attr, value)


def set_backend_override(mode: Optional[str]) -> None:
    """Set a per-thread backend preference ('nvidia_nim', 'self_hosted', or None)."""
    val = str(mode or "").strip().lower()
    _mirror_thread_state("backend_override", val if val in ("nvidia_nim", "self_hosted") else None)


def get_backend_override() -> Optional[str]:
    return getattr(_thread_state, "backend_override", None)


def set_job_context(job_id: Optional[str] = None, user_id: Optional[int] = None,
                    project_id: Optional[int] = None) -> None:
    """Set per-thread Phonos job attribution headers for local FyreFly Cloud forwarders."""
    if job_id is None and user_id is None and project_id is None:
        _mirror_thread_state("job_context", None)
        return
    ctx: Dict[str, str] = {}
    if job_id:
        ctx["X-Phonos-Job-Id"] = str(job_id).strip()[:128]
    if user_id is not None and str(user_id).strip().isdigit():
        ctx["X-Phonos-User-Id"] = str(int(user_id))
    if project_id is not None and str(project_id).strip().isdigit():
        ctx["X-Phonos-Project-Id"] = str(int(project_id))
    _mirror_thread_state("job_context", ctx or None)


def get_job_context() -> Dict[str, str]:
    return dict(getattr(_thread_state, "job_context", None) or {})


def is_loopback_url(url: str) -> bool:
    """True when ``url`` points to loopback (127.0.0.1 / localhost)."""
    try:
        parsed = urlparse(str(url or ""))
    except ValueError:
        return False
    return (parsed.hostname or "").lower() in ("127.0.0.1", "localhost")


def job_context_headers(url: str) -> Dict[str, str]:
    """Internal Phonos job headers, attached ONLY on loopback URLs (never sent externally)."""
    if not is_loopback_url(url):
        return {}
    return get_job_context()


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


def is_nvidia_url(url: str) -> bool:
    """True only for NVIDIA-operated HTTPS hosts (the only places the NVIDIA key may be sent)."""
    parsed = urlparse(str(url or ""))
    host = (parsed.hostname or "").lower()
    return parsed.scheme == "https" and (host == "nvidia.com" or host.endswith(".nvidia.com"))


def upstream_key(url: str, key) -> str:
    """The NVIDIA key for ``url``: empty for self-hosted endpoints so it never leaves NVIDIA."""
    return str(key) if is_nvidia_url(url) else ""


def auth_headers(url: str, key) -> Dict[str, str]:
    value = upstream_key(url, key)
    return {"Authorization": f"Bearer {value}"} if value else {}


def key_missing(url: str, key) -> bool:
    """True when ``url`` needs an NVIDIA key and none is configured."""
    return is_nvidia_url(url) and not key


# NVIDIA's hosted API holds the first POST open for a few minutes at most (see HOSTED_WAIT_SECONDS below).
# A self-hosted Phonos container or a local NIM has no such limit: the same POST stays open until the
# prediction is finished, which takes minutes to an hour. With the short timeouts every job that ran longer failed with a read timeout while
# the container was still computing.
SELF_HOSTED_READ_TIMEOUT = 3 * 3600.0


def post_read_timeout(url: str, nvidia_default: float) -> float:
    """Read timeout (s) for a worker's first POST to ``url``.

    ``nvidia_default`` is kept for NVIDIA's cloud; any other endpoint gets
    ``PHONOS_SELFHOSTED_READ_TIMEOUT`` (default 3 h), never less than ``nvidia_default``.
    """
    if is_nvidia_url(url):
        return nvidia_default
    try:
        configured = float(os.environ.get("PHONOS_SELFHOSTED_READ_TIMEOUT") or SELF_HOSTED_READ_TIMEOUT)
    except ValueError:
        configured = SELF_HOSTED_READ_TIMEOUT
    if not 0 < configured < float("inf"):  # also rejects nan
        configured = SELF_HOSTED_READ_TIMEOUT
    return max(nvidia_default, configured)


# How NVIDIA's hosted API behaves (measured 2026-12-11 against health.api.nvidia.com):
#   * the POST stays open until the result is ready. ``NVCF-POLL-SECONDS`` is the longest it stays open;
#   * when that time is up the answer is an empty 504 and the job is gone: both status endpoints then say
#     404/410. A short value therefore kills every job that runs or queues longer than it (an MSA search that
#     needs 9 s fails with a value of 2), and sending the job again after a 504 cannot duplicate it.
# So always ask for a long wait. Connections idle for ~340 s are cut on the way, hence not more than 300.
HOSTED_WAIT_SECONDS = 300
HOSTED_READ_TIMEOUT = HOSTED_WAIT_SECONDS + 30.0
HOSTED_ATTEMPTS = 3
_RETRY_STATUS = (429, 502, 503, 504)


class NimServiceError(Exception):
    """NVIDIA's hosted service could not run the job (the input is not the problem)."""


def hosted_wait_headers(url: str) -> Dict[str, str]:
    """``NVCF-POLL-SECONDS`` for NVIDIA's cloud, nothing for a self-hosted endpoint."""
    return {"NVCF-POLL-SECONDS": str(HOSTED_WAIT_SECONDS)} if is_nvidia_url(url) else {}


def service_error(url: str, status: int, label: str, attempts: int = 1) -> Optional[str]:
    """A message for a hosted-service failure, or None when ``status`` says something about the request."""
    if not is_nvidia_url(url):
        return None
    tries = f" after {attempts} attempts" if attempts > 1 else ""
    own = f"Your input is not the problem. Retry later, or run {label} on your own GPU from the Model Library."
    if status == 504:
        return (f"NVIDIA's hosted {label} service did not finish the job in time{tries} (HTTP 504): "
                f"it is overloaded or down. {own}")
    if status in (502, 503):
        return f"NVIDIA's hosted {label} service is unavailable{tries} (HTTP {status}). {own}"
    if status == 429:
        return (f"NVIDIA's rate limit for this API key was reached{tries} (HTTP 429). "
                "Wait a minute and submit fewer jobs at once.")
    if status == 410:
        return (f"NVIDIA has shut down its hosted {label} service (HTTP 410). "
                f"Run {label} on your own GPU from the Model Library, or use another model.")
    return None


def _retry_delay(response: Any, attempt: int) -> float:
    try:
        wait = float(response.headers.get("Retry-After") or 0)
    except (TypeError, ValueError):
        wait = 0.0
    if wait <= 0:
        wait = (10.0 if response.status_code == 429 else 2.0) * attempt
    return min(wait, 60.0)


def post_job(url: str, *, headers: Dict[str, str], json: Any, label: str, connect_timeout: float = 20,
             read_timeout: float = HOSTED_READ_TIMEOUT, attempts: int = HOSTED_ATTEMPTS) -> Any:
    """POST a prediction. NVIDIA's cloud gets the full wait, and 429/502/503/504 are retried.

    Self-hosted / FyreFly Cloud endpoints safely retry ``ConnectionError``, ``429`` and ``503`` (never ``504``
    or ``ReadTimeout`` to avoid duplicate GPU billing) and receive loopback-only job attribution headers.
    """
    import requests

    if not is_nvidia_url(url):
        call_headers = dict(headers or {})
        for k, v in job_context_headers(url).items():
            call_headers.setdefault(k, v)
        if is_loopback_url(url) and not any(k.lower() == "idempotency-key" for k in call_headers):
            call_headers["Idempotency-Key"] = f"nim-{uuid.uuid4().hex}"
        timeout = (connect_timeout, post_read_timeout(url, read_timeout))
        local_attempts = max(1, int(attempts))
        response = None
        for attempt in range(1, local_attempts + 1):
            try:
                response = requests.post(url=url, headers=call_headers, json=json, timeout=timeout)
            except requests.exceptions.ConnectionError as exc:
                if attempt < local_attempts:
                    delay = min(10.0, 2.0 * attempt)
                    logger.warning("%s connection error on %s (attempt %s/%s: %s), retrying in %.0fs",
                                   label, url, attempt, local_attempts, exc, delay)
                    time.sleep(delay)
                    continue
                raise
            if response.status_code in (429, 503) and attempt < local_attempts:
                delay = _retry_delay(response, attempt)
                logger.warning("%s answered HTTP %s (attempt %s/%s), next attempt in %.0fs",
                               label, response.status_code, attempt, local_attempts, delay)
                time.sleep(delay)
                continue
            return response
        return response
    headers = {**headers, **hosted_wait_headers(url)}
    timeout = (connect_timeout, max(read_timeout, HOSTED_READ_TIMEOUT))
    for attempt in range(1, attempts + 1):
        response = requests.post(url=url, headers=headers, json=json, timeout=timeout)
        if response.status_code in _RETRY_STATUS and attempt < attempts:
            delay = _retry_delay(response, attempt)
            logger.warning("Hosted %s answered HTTP %s (attempt %s/%s), next attempt in %.0fs",
                           label, response.status_code, attempt, attempts, delay)
            time.sleep(delay)
            continue
        break
    message = service_error(url, response.status_code, label, attempt)
    if message:
        raise NimServiceError(message)
    return response


def reset_cache() -> None:
    """Forget cached overrides (also in a second copy imported as top-level ``nim_endpoints``)."""
    import sys

    global _cache
    _cache = None
    for name in ("nim_endpoints", "production.nim_endpoints"):
        other = sys.modules.get(name)
        if other is not None and getattr(other, "_cache", None) is not None:
            other._cache = None


def resolve_url(model_ids: Iterable[str] | str, env_var: str, default: str,
                overrides: Dict[str, str], base: str) -> str:
    """The module-docstring precedence applied to the given ``overrides`` and NIM ``base`` URL (no I/O)."""
    backend = get_backend_override()
    if backend == "nvidia_nim" and default.startswith(CLOUD_BASE):
        return default
    explicit = (os.environ.get(env_var) or "").strip() if env_var else ""
    if explicit:
        return explicit
    ids = [model_ids] if isinstance(model_ids, str) else list(model_ids)
    for mid in ids:
        if overrides.get(mid):
            return overrides[mid]
    if base and base != CLOUD_BASE and default.startswith(CLOUD_BASE):
        return base + default[len(CLOUD_BASE):]
    return default


def nim_url(model_ids: Iterable[str] | str, env_var: str, default: str) -> str:
    """Return the effective URL for a built-in NIM model (see module docstring)."""
    overrides, base = _load()
    return resolve_url(model_ids, env_var, default, overrides, base)


import sys as _sys  # noqa: E402
_sys.modules.setdefault("nim_endpoints", _sys.modules[__name__])
_sys.modules.setdefault("production.nim_endpoints", _sys.modules[__name__])
