"""Hugging Face access for gated model weights (Model Library).

The token is the instance key of the ``huggingface`` provider (Server Settings -> API Keys,
stored encrypted, or ``HF_TOKEN`` in the environment). It is sent only to huggingface.co
and, at deploy time, into the model container so it can download the weights.

Gated repos need two things from the admin: a read token, and accepting the model's terms
on its Hugging Face page with the same account. ``status()`` reports which one is missing.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Iterable, Optional, Tuple

HF = "https://huggingface.co"
TOKEN_URL = HF + "/settings/tokens/new?tokenType=read"
_CACHE: Dict[Tuple[str, str], Tuple[float, Any]] = {}
TTL_S = 300.0


def token(db=None) -> str:
    try:
        from .model_providers import resolve_provider_credentials

        return (resolve_provider_credentials("huggingface", db=db) or {}).get("api_key") or ""
    except Exception:  # noqa: BLE001
        return ""


def _get(path: str, tok: str, timeout: float = 8.0) -> Tuple[Optional[int], Dict[str, Any]]:
    req = urllib.request.Request(HF + path, headers={"Authorization": f"Bearer {tok}", "Accept": "application/json",
                                                     "User-Agent": "phonos-hf-access/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec B310 - fixed huggingface.co host
            try:
                return resp.status, json.loads(resp.read(65536).decode("utf-8", "replace") or "{}")
            except ValueError:
                return resp.status, {}
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read(4096).decode("utf-8", "replace") or "{}")
        except ValueError:
            body = {}
        return exc.code, body if isinstance(body, dict) else {}
    except Exception:  # noqa: BLE001 - offline, DNS, TLS
        return None, {}


def _cached(key: Tuple[str, str], fn, fresh: bool):
    hit = _CACHE.get(key)
    if hit and not fresh and time.monotonic() - hit[0] < TTL_S:
        return hit[1]
    val = fn()
    _CACHE[key] = (time.monotonic(), val)
    return val


def whoami(tok: str, fresh: bool = False) -> Dict[str, Any]:
    def run():
        code, body = _get("/api/whoami-v2", tok)
        if code == 200:
            return {"ok": True, "user": body.get("name") or ""}
        if code in (401, 403):
            return {"ok": False, "error": "Hugging Face rejected the token."}
        return {"ok": False, "error": "Hugging Face not reachable from this server." if code is None else f"HTTP {code}"}
    return _cached(("whoami", tok[-8:]), run, fresh)


def repo_access(repo: str, tok: str, fresh: bool = False) -> Dict[str, Any]:
    """``{state: granted | pending | denied | error}`` for a (gated) model repo."""
    def run():
        code, body = _get(f"/api/models/{urllib.parse.quote(repo, safe='/')}/auth-check", tok)
        if code == 200:
            return {"state": "granted"}
        msg = str(body.get("error") or "")
        if code == 403 and "pending" in msg.lower():
            return {"state": "pending", "detail": "Access requested; waiting for the model authors to approve it."}
        if code in (401, 403):
            return {"state": "denied", "detail": "Accept the model's terms on its Hugging Face page with this account."}
        if code == 404:
            return {"state": "error", "detail": "Model repository not found on Hugging Face."}
        return {"state": "error", "detail": "Hugging Face not reachable from this server." if code is None else f"HTTP {code}"}
    return _cached((repo, tok[-8:]), run, fresh)


def status(models: Iterable[Dict[str, Any]], db=None, fresh: bool = False) -> Dict[str, Any]:
    """Token state plus access per gated catalog model: ``{token, user, error, models: {id: {...}}}``."""
    tok = token(db)
    out: Dict[str, Any] = {"token": bool(tok), "user": "", "error": "", "token_url": TOKEN_URL, "models": {}}
    gated = [m for m in models if (m.get("hf_gated") or {}).get("repo")]
    if tok:
        who = whoami(tok, fresh)
        out["user"] = who.get("user", "")
        out["error"] = who.get("error", "")
    for m in gated:
        repo = m["hf_gated"]["repo"]
        entry = {"repo": repo, "url": f"{HF}/{repo}"}
        if not tok:
            entry.update(state="no-token", detail="Add a Hugging Face read token.")
        elif out["error"]:
            entry.update(state="error", detail=out["error"])
        else:
            entry.update(repo_access(repo, tok, fresh))
        out["models"][m["id"]] = entry
    return out
