"""Copilot browser (agent/browser.py, deploy/browser/server.py, helpers/browser_container.py) and fetch_url."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from phonos_app.agent import browser, websearch
from phonos_app.agent.tools import TOOLS, ToolContext, ToolError, execute_tool
from phonos_app.helpers import browser_container as bc

SERVER = Path(__file__).resolve().parents[1] / "deploy" / "browser" / "server.py"


def _server_module():
    spec = importlib.util.spec_from_file_location("phonos_browser_server", SERVER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # playwright is imported lazily in main()
    return module


def _resolver(mapping):
    def resolve(host, port, proto=0):
        return [(2, 1, 6, "", (address, port)) for address in mapping[host]]
    return resolve


def test_sidecar_guard_blocks_private_targets():
    server = _server_module()
    server._dns_cache.clear()
    resolver = _resolver({"example.org": ["93.184.216.34"], "evil.test": ["93.184.216.34", "10.0.0.5"],
                          "meta.test": ["169.254.169.254"], "v6.test": ["::ffff:127.0.0.1"]})
    assert server.guard("https://example.org/x", resolver) == (True, "")
    assert server.guard("https://evil.test/", resolver)[0] is False  # one private address is enough
    assert server.guard("http://meta.test/latest", resolver)[0] is False
    assert server.guard("http://v6.test/", resolver)[0] is False
    assert server.guard("http://example.org:5432/", resolver)[0] is False
    assert server.guard("file:///etc/passwd", resolver)[0] is False
    assert server.guard("https://user:pw@example.org/", resolver)[0] is False
    assert server.guard("data:text/html,hi", resolver)[0] is True


def test_managed_container_is_isolated():
    body = bc.create_body("phonos/browser:x", "tok")
    hc = body["HostConfig"]
    assert hc["NetworkMode"] == bc.NETWORK != "host"
    assert hc["PortBindings"]["8790/tcp"][0]["HostIp"] == "127.0.0.1"
    assert hc["CapDrop"] == ["ALL"] and "no-new-privileges:true" in hc["SecurityOpt"] and not hc["Privileged"]


def _ctx(**extras):
    return ToolContext(db=None, user_id=3, chat_id=9, extras={"browser_enabled": True, **extras})


def test_browser_tools_shape_pages_and_check_urls(monkeypatch):
    sent = []

    def fake_call(action, payload):
        sent.append((action, payload))
        return {"ok": True, "url": "https://example.org/", "title": "Example", "text": "Hello " * 4000,
                "elements": [{"ref": 1, "tag": "a", "name": "More", "href": "https://example.org/more"},
                             {"ref": 2, "tag": "input", "type": "search", "name": "Search"}],
                "elements_total": 2, "blocked_requests": ["http://10.0.0.1/ (local or private address)"]}

    monkeypatch.setattr(browser, "call", fake_call)
    monkeypatch.setattr(websearch, "_check_public_url", lambda url: url)
    result = browser.browser_open(_ctx(), {"url": "example.org"})
    assert sent[0] == ("open", {"session": "u3-c9", "url": "https://example.org"})
    assert result["elements"] == ['[1] a "More" → https://example.org/more', '[2] input[search] "Search"']
    assert result["text_truncated"] and len(result["text"]) == browser.MAX_TEXT_FOR_MODEL
    assert result["blocked_requests"]
    browser.browser_type(_ctx(), {"ref": 2, "text": "GFP", "submit": True})
    assert sent[-1] == ("type", {"session": "u3-c9", "ref": 2, "text": "GFP", "submit": True})
    with pytest.raises(ToolError):
        browser.browser_click(_ctx(), {})


def test_browser_open_refuses_private_urls():
    with pytest.raises(ToolError) as info:
        browser.browser_open(_ctx(), {"url": "http://127.0.0.1:5000/admin"})
    assert "blocked" in str(info.value)


def test_browser_tools_are_off_unless_enabled_and_need_approval_to_act():
    with pytest.raises(ToolError):
        execute_tool(ToolContext(db=None, user_id=1, extras={}), "browser_snapshot", {})
    assert TOOLS["browser_click"].approval and TOOLS["browser_type"].approval
    assert not TOOLS["browser_open"].approval


def test_screenshot_becomes_an_image_artifact(monkeypatch):
    import base64

    png = b"\x89PNG\r\n\x1a\n" + b"x" * 40
    monkeypatch.setattr(browser, "call", lambda action, payload: {
        "ok": True, "url": "https://example.org/", "title": "Example", "mime": "image/png",
        "image_base64": base64.b64encode(png).decode()})
    from phonos_app.agent import artifact_tools

    made = {}

    def fake_new(ctx, *, kind, title, content, note="", language="", project_id=None):
        made.update(kind=kind, content=content)
        return {"uid": "art_1"}, {"type": "artifact"}

    monkeypatch.setattr(artifact_tools, "new_artifact", fake_new)
    result = browser.browser_screenshot(_ctx(), {})
    assert made["kind"] == "image" and made["content"].startswith("data:image/png;base64,")
    assert result["artifact"]["uid"] == "art_1" and "_artifact_event" in result


# --------------------------------------------------------------------------- fetch_url
def test_public_ip_rules():
    for address in ("10.1.2.3", "127.0.0.1", "::1", "::ffff:192.168.0.1", "100.64.0.1", "169.254.169.254",
                    "fd12::1", "0.0.0.0", "224.0.0.1"):
        assert not websearch.is_public_ip(address), address
    assert websearch.is_public_ip("1.1.1.1") and websearch.is_public_ip("2606:4700::1111")


def test_fetch_connects_to_the_checked_address_and_reads_main_content(monkeypatch):
    monkeypatch.setattr(websearch, "_uses_proxy", lambda scheme: False)
    lookups = []

    def fake_resolve(host, port):
        lookups.append(host)
        return "93.184.216.34"

    monkeypatch.setattr(websearch, "resolve_public", fake_resolve)
    page = ("<html><head><title>GFP</title></head><body><nav>Menu Home About</nav><main><h1>GFP</h1>"
            + "<p>" + "Green fluorescent protein fluoresces. " * 30 + "</p></main><footer>Imprint</footer></body></html>")
    seen = {}

    def fake_get(url, headers):
        seen["url"] = url
        return 200, {"content-type": "text/html; charset=utf-8"}, page.encode()

    monkeypatch.setattr(websearch, "_pinned_get", fake_get)
    result = websearch.fetch("https://example.org/gfp", 600)
    assert result["title"] == "GFP" and "Menu" not in result["text"] and "Imprint" not in result["text"]
    assert result["truncated"] and result["next_offset"] == 600
    more = websearch.fetch("https://example.org/gfp", 600, offset=600)
    assert more["text"] and more["text"] != result["text"]


def test_redirects_to_private_addresses_are_refused(monkeypatch):
    monkeypatch.setattr(websearch, "_uses_proxy", lambda scheme: False)
    monkeypatch.setattr(websearch, "resolve_public", lambda host, port: "93.184.216.34")
    monkeypatch.setattr(websearch, "_pinned_get",
                        lambda url, headers: (302, {"location": "http://127.0.0.1/admin"}, b""))
    with pytest.raises(websearch.WebError):
        websearch.fetch("https://example.org/")


def test_pdf_pages_are_read_as_text(monkeypatch):
    pypdf = pytest.importorskip("pypdf")
    import io

    writer = pypdf.PdfWriter()
    writer.add_blank_page(width=200, height=200)
    buffer = io.BytesIO()
    writer.write(buffer)
    monkeypatch.setattr(websearch, "_open_bytes",
                        lambda url, accept: (buffer.getvalue(), "application/pdf", url))
    result = websearch.fetch("https://example.org/paper.pdf")
    assert result["content_type"] == "application/pdf" and "[page 1]" in result["text"]


def test_browser_waits_for_chromium(monkeypatch):
    from unittest.mock import Mock, call

    connection = Mock()
    connection.getresponse.side_effect = [ConnectionResetError(), Mock(status=200, read=lambda _: b'{"ok":true}')]
    monkeypatch.setattr(bc.http.client, "HTTPConnection", lambda *a, **kw: connection)
    bc._wait_ready(8790)
    assert connection.request.call_args_list == [call("GET", "/health")] * 2
    assert connection.close.call_count == 2


def test_browser_rejects_unhealthy_response(monkeypatch):
    from unittest.mock import Mock

    connection = Mock()
    connection.getresponse.return_value = Mock(status=200, read=lambda _: b'{"ok":false}')
    monkeypatch.setattr(bc.http.client, "HTTPConnection", lambda *a, **kw: connection)
    with pytest.raises(bc.BrowserPreparing):
        bc._wait_ready(8790, timeout=0)
