#!/usr/bin/env python3
"""Phonos Browser: a headless Chromium that Copilot drives through a small HTTP API.

Runs in its own container (``phonos-browser``), never inside the Phonos web
process.  Phonos talks to it with a shared token (``X-Phonos-Browser-Token``).

API (POST JSON, answer JSON):

    /v1/open        {session, url}                     navigate, return a snapshot
    /v1/snapshot    {session}                          page text + numbered interactive elements
    /v1/click       {session, ref | text}              click an element, return a snapshot
    /v1/type        {session, ref, text, submit?}      fill a field (Enter with submit), snapshot
    /v1/scroll      {session, direction}               scroll by a screen, snapshot
    /v1/back        {session}                          history back, snapshot
    /v1/screenshot  {session, full_page?}              PNG (base64)
    /v1/close       {session}                          close the session's context
    GET /health

Isolation and guard rails:

* one browser *context* per session (cookies, storage, cache), no persistent
  profile; idle sessions are closed after ``IDLE_SECONDS``; at most
  ``MAX_SESSIONS`` at once,
* every request the page makes (documents, scripts, XHR, images …) passes
  ``guard`` first: only http/https on ports 80/443 to hosts whose every DNS
  address is public; anything else (localhost, the Docker host, private and
  link-local ranges such as cloud metadata) is aborted,
* downloads are refused, service workers blocked, dialogs dismissed,
* each action has a time limit; the page's text goes back to Copilot as data.

Standard library plus Playwright; the HTTP server handles one request at a time
(Playwright's sync API is single-threaded), which is enough for a sidecar.
"""

from __future__ import annotations

import base64
import hmac
import ipaddress
import json
import os
import socket
import sys
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer

TOKEN = os.environ.get("PHONOS_BROWSER_TOKEN", "")
PORT = int(os.environ.get("PHONOS_BROWSER_PORT", "8790"))
IDLE_SECONDS = 600
MAX_SESSIONS = 6
ACTION_TIMEOUT_MS = 30000
MAX_TEXT = 40000
MAX_ELEMENTS = 150
ALLOWED_PORTS = {80, 443}
VIEWPORT = {"width": 1280, "height": 900}


# --------------------------------------------------------------------------- guard
def is_public_ip(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(str(address).split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip.sixtofour is not None:
            ip = ip.sixtofour
        elif ip.teredo is not None:
            return False
    if ip.is_multicast or ip.is_loopback or ip.is_link_local or ip.is_private or ip.is_reserved \
            or ip.is_unspecified:
        return False
    return bool(ip.is_global)


_dns_cache: dict[tuple[str, int], tuple[bool, float]] = {}


def guard(url: str, resolver=socket.getaddrinfo) -> tuple[bool, str]:
    """``(allowed, reason)`` for one request URL."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme in ("data", "blob", "about"):
        return True, ""
    if parsed.scheme not in ("http", "https"):
        return False, f"scheme {parsed.scheme or '?'} is not allowed"
    if parsed.username or parsed.password:
        return False, "credentials in URLs are not allowed"
    host = parsed.hostname or ""
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if not host:
        return False, "no host"
    if port not in ALLOWED_PORTS:
        return False, f"port {port} is not allowed"
    key = (host, port)
    hit = _dns_cache.get(key)
    if hit and time.monotonic() - hit[1] < 60:
        return (True, "") if hit[0] else (False, "local or private address")
    try:
        addresses = [info[4][0] for info in resolver(host, port, proto=socket.IPPROTO_TCP)]
    except OSError:
        return False, f"host not found: {host}"
    ok = bool(addresses) and all(is_public_ip(a) for a in addresses)
    _dns_cache[key] = (ok, time.monotonic())
    return (True, "") if ok else (False, "local or private address")


# --------------------------------------------------------------------------- browser
SNAPSHOT_JS = """
(maxElements) => {
  const visible = (el) => {
    const r = el.getBoundingClientRect();
    const s = window.getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
  };
  document.querySelectorAll('[data-phonos-ref]').forEach(el => el.removeAttribute('data-phonos-ref'));
  const sel = 'a[href], button, input:not([type=hidden]), select, textarea, [role=button], [role=link], ' +
              '[role=tab], [role=menuitem], [role=checkbox], summary, [contenteditable=true]';
  const out = [];
  let n = 0;
  for (const el of document.querySelectorAll(sel)) {
    if (!visible(el)) continue;
    n += 1;
    if (out.length >= maxElements) continue;
    el.setAttribute('data-phonos-ref', String(n));
    const name = (el.getAttribute('aria-label') || el.innerText || el.value || el.getAttribute('placeholder') ||
                  el.getAttribute('title') || el.getAttribute('alt') || '').trim().replace(/\\s+/g, ' ').slice(0, 120);
    const item = {ref: n, tag: el.tagName.toLowerCase(), name};
    if (el.getAttribute('role')) item.role = el.getAttribute('role');
    if (el.type && el.tagName !== 'BUTTON') item.type = el.type;
    if (el.href) item.href = el.href.slice(0, 300);
    if (el.disabled) item.disabled = true;
    out.push(item);
  }
  return {elements: out, total: n, text: (document.body ? document.body.innerText : '')};
}
"""


class Browser:
    def __init__(self, playwright, executable: str | None = None):
        args = ["--disable-dev-shm-usage", "--no-first-run", "--disable-background-networking",
                "--disable-component-update", "--disable-sync", "--disable-features=ServiceWorker"]
        self.browser = playwright.chromium.launch(headless=True, args=args, chromium_sandbox=False,
                                                  executable_path=executable or None)
        self.sessions: dict[str, dict] = {}

    def session(self, sid: str, create: bool = True) -> dict:
        self.reap()
        item = self.sessions.get(sid)
        if item is None:
            if not create:
                raise KeyError("No open page in this chat; call browser_open first.")
            if len(self.sessions) >= MAX_SESSIONS:
                oldest = min(self.sessions, key=lambda k: self.sessions[k]["used"])
                self.close(oldest)
            context = self.browser.new_context(viewport=VIEWPORT, accept_downloads=False,
                                               service_workers="block", java_script_enabled=True,
                                               user_agent=None, locale="en-US")
            context.set_default_timeout(ACTION_TIMEOUT_MS)
            blocked: list[str] = []

            def handler(route, request=None):
                url = (request or route.request).url
                allowed, reason = guard(url)
                if allowed:
                    route.continue_()
                else:
                    blocked.append(f"{url[:160]} ({reason})")
                    route.abort("blockedbyclient")

            context.route("**/*", handler)
            page = context.new_page()
            page.on("dialog", lambda dialog: dialog.dismiss())
            item = {"context": context, "page": page, "used": time.monotonic(), "blocked": blocked}
            self.sessions[sid] = item
        item["used"] = time.monotonic()
        # Popups replace the current page so the model always sees the newest tab.
        pages = item["context"].pages
        if pages and pages[-1] is not item["page"]:
            item["page"] = pages[-1]
        return item

    def close(self, sid: str) -> bool:
        item = self.sessions.pop(sid, None)
        if item:
            try:
                item["context"].close()
            except Exception:  # noqa: BLE001
                pass
        return item is not None

    def reap(self) -> None:
        now = time.monotonic()
        for sid in [k for k, v in self.sessions.items() if now - v["used"] > IDLE_SECONDS]:
            self.close(sid)

    def snapshot(self, item: dict, offset: int = 0) -> dict:
        page = item["page"]
        try:
            page.wait_for_load_state("domcontentloaded", timeout=5000)
        except Exception:  # noqa: BLE001
            pass
        data = page.evaluate(SNAPSHOT_JS, MAX_ELEMENTS)
        text = " \n".join(line.strip() for line in str(data.get("text") or "").splitlines() if line.strip())
        out = {
            "url": page.url,
            "title": page.title()[:300],
            "text": text[offset:offset + MAX_TEXT],
            "text_chars": len(text),
            "elements": data.get("elements") or [],
            "elements_total": data.get("total") or 0,
        }
        if offset + MAX_TEXT < len(text):
            out["next_offset"] = offset + MAX_TEXT
        if item["blocked"]:
            out["blocked_requests"] = item["blocked"][-10:]
            item["blocked"].clear()
        return out

    def locate(self, item: dict, body: dict):
        page = item["page"]
        if body.get("ref") not in (None, ""):
            return page.locator(f'[data-phonos-ref="{int(body["ref"])}"]').first
        if body.get("text"):
            return page.get_by_text(str(body["text"])[:200], exact=False).first
        raise ValueError("Give ref (from the snapshot) or text.")

    def handle(self, action: str, body: dict) -> dict:
        sid = str(body.get("session") or "default")[:80]
        if action == "close":
            return {"ok": True, "closed": self.close(sid)}
        if action == "open":
            url = str(body.get("url") or "").strip()
            allowed, reason = guard(url)
            if not allowed:
                raise ValueError(f"This URL is blocked: {reason}.")
            item = self.session(sid)
            response = item["page"].goto(url, wait_until="domcontentloaded", timeout=ACTION_TIMEOUT_MS)
            out = self.snapshot(item)
            out["status"] = response.status if response else None
            return {"ok": True, **out}
        item = self.session(sid, create=False)
        page = item["page"]
        if action == "snapshot":
            return {"ok": True, **self.snapshot(item, int(body.get("offset") or 0))}
        if action == "click":
            self.locate(item, body).click(timeout=ACTION_TIMEOUT_MS)
            page.wait_for_timeout(600)
            return {"ok": True, **self.snapshot(self.session(sid, create=False))}
        if action == "type":
            target = self.locate(item, body)
            target.fill(str(body.get("text") or "")[:5000], timeout=ACTION_TIMEOUT_MS)
            if body.get("submit"):
                target.press("Enter")
                page.wait_for_timeout(800)
            return {"ok": True, **self.snapshot(self.session(sid, create=False))}
        if action == "scroll":
            delta = -VIEWPORT["height"] if body.get("direction") == "up" else VIEWPORT["height"]
            page.mouse.wheel(0, delta)
            page.wait_for_timeout(300)
            return {"ok": True, **self.snapshot(item)}
        if action == "back":
            page.go_back(timeout=ACTION_TIMEOUT_MS)
            return {"ok": True, **self.snapshot(item)}
        if action == "screenshot":
            png = page.screenshot(full_page=bool(body.get("full_page")), type="png", timeout=ACTION_TIMEOUT_MS)
            if len(png) > 350_000:
                png = page.screenshot(full_page=False, type="jpeg", quality=60, timeout=ACTION_TIMEOUT_MS)
                mime = "image/jpeg"
            else:
                mime = "image/png"
            return {"ok": True, "url": page.url, "title": page.title()[:300], "mime": mime,
                    "image_base64": base64.b64encode(png).decode("ascii")}
        raise ValueError(f"Unknown action {action}.")


# --------------------------------------------------------------------------- http
def make_handler(browser: Browser):
    class Handler(BaseHTTPRequestHandler):
        server_version = "PhonosBrowser/1"

        def log_message(self, fmt, *args):  # quiet
            return

        def _send(self, status: int, payload: dict) -> None:
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _authorised(self) -> bool:
            given = self.headers.get("X-Phonos-Browser-Token", "")
            return bool(TOKEN) and hmac.compare_digest(given, TOKEN)

        def do_GET(self):  # noqa: N802
            if self.path == "/health":
                self._send(200, {"ok": True, "sessions": len(browser.sessions)})
            else:
                self._send(404, {"ok": False, "error": "not found"})

        def do_POST(self):  # noqa: N802
            if not self._authorised():
                self._send(401, {"ok": False, "error": "unauthorised"})
                return
            if not self.path.startswith("/v1/"):
                self._send(404, {"ok": False, "error": "not found"})
                return
            try:
                length = min(int(self.headers.get("Content-Length") or 0), 1_000_000)
                body = json.loads(self.rfile.read(length) or b"{}")
                self._send(200, browser.handle(self.path[4:], body if isinstance(body, dict) else {}))
            except (KeyError, ValueError) as exc:
                self._send(400, {"ok": False, "error": str(exc).strip("'\"")})
            except Exception as exc:  # noqa: BLE001 - Playwright errors become readable answers
                message = str(exc).splitlines()[0][:400] if str(exc) else type(exc).__name__
                self._send(502, {"ok": False, "error": message})

    return Handler


def main() -> int:
    if not TOKEN:
        print("PHONOS_BROWSER_TOKEN is not set", file=sys.stderr)
        return 2
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        browser = Browser(playwright, os.environ.get("PHONOS_BROWSER_EXECUTABLE"))
        server = HTTPServer((os.environ.get("PHONOS_BROWSER_HOST", "0.0.0.0"), PORT), make_handler(browser))
        print(f"Phonos Browser listening on {PORT}", flush=True)
        server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
