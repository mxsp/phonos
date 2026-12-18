#!/usr/bin/env python3
"""Live-verify the two-tier model policy against the production server (port 5041).

Safety: this script never invokes the frontier tier (Prometheus).  It only inspects the
tier/config endpoints and runs one chat turn whose orchestrator model is explicitly pinned
to ``alias:helios`` (DeepSeek-V4.1-Flash).  Any assertion that the response used a
Prometheus target fails the check.

Usage:
    .venv/bin/python scripts/verify_tiers_live.py [--base-url http://127.0.0.1:5041]
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import urllib.error
import urllib.request

DEFAULT_BASE = "http://127.0.0.1:5041"
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROD_DB = os.path.join(REPO_ROOT, ".data", "production", "phonos.db")


def _session_token() -> str:
    env = os.environ.get("PHONOS_SESSION_TOKEN", "").strip()
    if env:
        return env
    if not os.path.isfile(PROD_DB):
        raise SystemExit(f"Production DB not found: {PROD_DB}")
    conn = sqlite3.connect(PROD_DB)
    try:
        row = conn.execute(
            "SELECT session_token FROM notebook_sessions "
            "WHERE user_id = 1 AND kernel_status IN ('idle', 'busy', 'starting') "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
    finally:
        conn.close()
    if not row or not row[0]:
        raise SystemExit("No active notebook session token; set PHONOS_SESSION_TOKEN.")
    return str(row[0])


def _request(base: str, token: str, method: str, path: str, body: dict | None = None,
             *, stream: bool = False, timeout: float = 180.0):
    data = None
    headers = {"Accept": "application/json, text/event-stream", "X-Notebook-Session": token}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base.rstrip("/") + path, data=data, headers=headers, method=method)
    try:
        resp = urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:1000]
        raise SystemExit(f"{method} {path} -> HTTP {exc.code}: {detail}") from exc
    if stream:
        return resp
    raw = resp.read().decode("utf-8", "replace")
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise SystemExit(f"{method} {path}: non-JSON response: {raw[:500]}") from exc


def _read_sse(resp) -> list[dict]:
    events: list[dict] = []
    buffer = ""
    for raw_line in resp:
        line = raw_line.decode("utf-8", "replace").rstrip("\r\n")
        if line.startswith("data:"):
            payload = line[len("data:"):].strip()
            if not payload or payload == "[DONE]":
                continue
            try:
                events.append(json.loads(payload))
            except ValueError:
                continue
        elif line == "":
            buffer = ""
    return events


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default=DEFAULT_BASE)
    parser.add_argument("--prompt", default="Reply with exactly: HELIOS_TIER_LIVE_OK")
    parser.add_argument("--timeout", type=float, default=180.0)
    args = parser.parse_args()

    token = _session_token()
    base = args.base_url

    # 1. Health + tier/config endpoints.
    health = _request(base, token, "GET", "/api/agent/health")
    if health.get("status") != "ok":
        raise SystemExit(f"Agent health not ok: {health}")

    tiers_resp = _request(base, token, "GET", "/api/agent/tiers")
    tiers = tiers_resp.get("tiers") or {}
    if not tiers.get("enabled"):
        raise SystemExit(f"Tier policy is not enabled on production: {tiers}")
    helios = tiers.get("helios") or {}
    prometheus = tiers.get("prometheus") or {}
    if helios.get("model") != "deepseek-v4.1-flash":
        raise SystemExit(f"Unexpected Helios route: {helios}")
    if prometheus and prometheus.get("model") != "kimi-k3.1-pro":
        raise SystemExit(f"Unexpected Prometheus route: {prometheus}")
    budget = tiers.get("frontier_budget") or {}
    if "limit" not in budget:
        raise SystemExit(f"Missing frontier budget in tiers payload: {tiers}")
    print(f"tiers OK: helios={helios.get('model')} prometheus={prometheus.get('model')} "
          f"budget={budget.get('limit')} policy={tiers.get('source')}")

    config = _request(base, token, "GET", "/api/agent/config")
    cfg_tiers = config.get("tiers") or {}
    if not cfg_tiers.get("enabled") or (cfg_tiers.get("helios") or {}).get("model") != "deepseek-v4.1-flash":
        raise SystemExit(f"/api/agent/config tiers payload mismatch: {cfg_tiers}")
    print(f"config OK: tier_policy={(config.get('settings') or {}).get('tier_policy')!r} "
          f"tier_frontier_calls={(config.get('settings') or {}).get('tier_frontier_calls')!r}")

    # 2. One Helios-only chat turn (orchestrator pinned to alias:helios; no team lead escalation).
    created = _request(base, token, "POST", "/api/agent/chats", {
        "provider": "alias",
        "model": "alias:helios",
        "title": "Tier policy live verification (Helios only)",
    })
    chat = created.get("chat") or {}
    chat_id = chat.get("id")
    if not chat_id:
        raise SystemExit(f"Could not create Helios chat: {created}")
    print(f"chat created: id={chat_id} model={chat.get('model')!r} provider={chat.get('provider')!r}")

    resp = _request(base, token, "POST", f"/api/agent/chats/{chat_id}/messages", {
        "message": args.prompt,
    }, stream=True, timeout=args.timeout)
    try:
        events = _read_sse(resp)
    finally:
        resp.close()

    done = next((e for e in reversed(events) if e.get("type") == "done"), None)
    if done is None:
        raise SystemExit(f"No done event in stream; got {len(events)} events: {events[-3:]}")
    if str(done.get("model") or "") == "kimi-k3.1-pro":
        raise SystemExit("ERROR: chat turn used Prometheus (kimi-k3.1-pro)")
    if str(done.get("model") or "") not in ("deepseek-v4.1-flash", "alias:helios"):
        raise SystemExit(f"Unexpected chat model in done event: {done.get('model')!r}")
    done_tiers = ((done.get("stats") or {}).get("tiers") or {})
    if not done_tiers.get("enabled"):
        raise SystemExit(f"done.stats.tiers missing/disabled: {done_tiers}")
    if (done_tiers.get("helios") or {}).get("model") != "deepseek-v4.1-flash":
        raise SystemExit(f"done.stats.tiers Helios mismatch: {done_tiers}")
    print(f"turn OK: model={done.get('model')} steps={done.get('steps')} "
          f"tiers_used={done_tiers.get('frontier_budget', {}).get('used')}")

    # 3. Confirm stored assistant reply came from the Helios chat and no Prometheus was recorded.
    fetched = _request(base, token, "GET", f"/api/agent/chats/{chat_id}")
    messages = fetched.get("messages") or []
    assistant = next((m for m in reversed(messages) if m.get("role") == "assistant"), None)
    if assistant is None:
        raise SystemExit("No stored assistant message after turn.")
    reply = str(assistant.get("content") or "")
    if "HELIOS_TIER_LIVE_OK" not in reply:
        raise SystemExit(f"Unexpected assistant reply: {reply[:300]!r}")
    print(f"reply OK: {reply.strip()[:160]!r}")

    # If any subagent events were emitted, ensure none ran on Prometheus.
    for ev in events:
        if ev.get("type") in ("subagent_start", "subagent_done", "subagent_progress"):
            if str(ev.get("model") or "") == "kimi-k3.1-pro":
                raise SystemExit(f"Prometheus subagent detected: {ev}")
    print("LIVE VERIFY PASSED (Helios only, no Prometheus calls).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
