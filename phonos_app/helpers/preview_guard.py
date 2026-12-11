"""Strict request limits for the public preview tunnel.

Phonos is normally reached on a trusted local network. When the dedicated
``preview.fyreflysystems.de`` Cloudflare tunnel is used, the origin is exposed to
the internet, so this guard adds an additional fixed-window cap in front of every
non-static request. Limits are intentionally small and can be tuned per host with
the ``PHONOS_PREVIEW_*`` environment variables.
"""
from __future__ import annotations

import os

from flask import jsonify, make_response, request

from .security import RateLimiter

DEFAULT_PREVIEW_HOST = "preview.fyreflysystems.de"
DEFAULT_RATE_LIMIT = 60       # requests per client IP per window
DEFAULT_API_RATE_LIMIT = 30   # stricter cap for /api/*
DEFAULT_LOGIN_LIMIT = 5       # POST /login attempts per client IP per window
DEFAULT_GLOBAL_LIMIT = 300    # all preview traffic, regardless of client IP
DEFAULT_WINDOW = 60
DEFAULT_LOGIN_WINDOW = 900


def _int_env(name: str, default: int, minimum: int = 1) -> int:
    try:
        return max(minimum, int(os.environ.get(name, str(default))))
    except (TypeError, ValueError):
        return default


def preview_hosts() -> set[str]:
    raw = os.environ.get("PHONOS_PREVIEW_HOSTS", DEFAULT_PREVIEW_HOST)
    return {part.strip().lower() for part in raw.split(",") if part.strip()}


def _request_host() -> str:
    return (request.host or "").split(":", 1)[0].strip().lower()


def is_preview_request() -> bool:
    """True when the current request arrived through the preview hostname."""
    return _request_host() in preview_hosts()


def client_ip() -> str:
    """Best-effort real client IP for a Cloudflare-proxied request."""
    cf_ip = (request.headers.get("CF-Connecting-IP") or "").strip()
    if cf_ip:
        return cf_ip
    forwarded = (request.headers.get("X-Forwarded-For") or "").strip()
    if forwarded:
        first = forwarded.split(",", 1)[0].strip()
        if first:
            return first
    return (request.remote_addr or "unknown").strip() or "unknown"


def _limited_response(retry_after: int) -> object:
    retry = max(1, int(retry_after))
    message = f"Too many requests on this preview server. Please try again in {retry} second(s)."
    if request.path.startswith("/api/"):
        resp = jsonify({
            "status": "error",
            "message": message,
            "retry_after": retry,
        })
        resp.status_code = 429
    else:
        resp = make_response(
            f"<!doctype html><meta charset='utf-8'><title>429 Too Many Requests</title>"
            f"<h1>429 — Too Many Requests</h1><p>{message}</p>",
            429,
        )
    resp.headers["Retry-After"] = str(retry)
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    return resp


def _check(identifier: str, limit: int, window: int, action: str) -> tuple[bool, int]:
    limited, retry_after = RateLimiter.is_rate_limited(
        identifier, limit=limit, window_seconds=window, action=action,
    )
    return bool(limited), int(retry_after or 1)


def register_preview_guard(app) -> None:
    """Install the guard on ``app``. A no-op for every non-preview Host header."""
    if os.environ.get("PHONOS_PREVIEW_GUARD", "1").strip().lower() in ("0", "false", "no", "off"):
        return

    rate_limit = _int_env("PHONOS_PREVIEW_RATE_LIMIT", DEFAULT_RATE_LIMIT)
    api_limit = _int_env("PHONOS_PREVIEW_API_RATE_LIMIT", DEFAULT_API_RATE_LIMIT)
    login_limit = _int_env("PHONOS_PREVIEW_LOGIN_LIMIT", DEFAULT_LOGIN_LIMIT)
    global_limit = _int_env("PHONOS_PREVIEW_GLOBAL_LIMIT", DEFAULT_GLOBAL_LIMIT)
    window = _int_env("PHONOS_PREVIEW_RATE_WINDOW", DEFAULT_WINDOW)
    login_window = _int_env("PHONOS_PREVIEW_LOGIN_WINDOW", DEFAULT_LOGIN_WINDOW)

    @app.before_request
    def _preview_guard():
        if not is_preview_request():
            return None
        # Static assets are immutable and cheap; leave them out so a normal page
        # load does not consume the tiny per-page request budget.
        if request.path.startswith("/static/") or request.path == "/favicon.ico":
            return None

        ip = client_ip()
        limited, retry = _check("preview:global", global_limit, window, "preview_global")
        if limited:
            return _limited_response(retry)

        if request.method == "POST" and request.path == "/login":
            limited, retry = _check(f"preview:login:{ip}", login_limit, login_window, "preview_login")
            if limited:
                return _limited_response(retry)

        if request.path.startswith("/api/"):
            limited, retry = _check(f"preview:api:{ip}", api_limit, window, "preview_api")
            if limited:
                return _limited_response(retry)

        limited, retry = _check(f"preview:http:{ip}", rate_limit, window, "preview_http")
        if limited:
            return _limited_response(retry)
        return None
