"""Relay operator console without login on the LAN (owner decision 2026-12-19).

    .venv/bin/python -m pytest tests/test_ffc_lan_no_login.py -q
"""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from phonos_app.routes import api_fyrefly_cloud as afc  # noqa: E402
from tests.test_cloud_workers import capp  # noqa: E402,F401
from tests.test_container_manager import flask_app  # noqa: E402,F401
from tests.test_fyrefly_cloud import fapp  # noqa: E402,F401
from tests.test_remote_workers import app, data_dir  # noqa: E402,F401

LAN = {"REMOTE_ADDR": "192.168.178.24"}


@pytest.fixture()
def relay_open(monkeypatch):
    monkeypatch.setattr(afc, "LAN_ADMIN_NO_LOGIN", True)
    monkeypatch.delenv("FYREFLY_CLOUD_ADMIN_ANYWHERE", raising=False)
    yield


def test_lan_request_needs_no_login_on_the_relay(fapp, relay_open):  # noqa: F811
    c = fapp.test_client()  # no session at all
    r = c.get("/api/admin/fyrefly-cloud", environ_base=LAN, base_url="http://192.168.178.38:8448")
    assert r.status_code == 200, r.data[:300]
    assert c.get("/fyrefly-cloud/console", environ_base=LAN, base_url="http://127.0.0.1:5051").status_code == 200


def test_public_tunnel_and_names_still_need_login(fapp, relay_open):  # noqa: F811
    c = fapp.test_client()
    # through Cloudflare: never open
    r = c.get("/api/admin/fyrefly-cloud", environ_base=LAN, headers={"CF-Ray": "x"},
              base_url="http://192.168.178.38:8448")
    assert r.status_code in (302, 401, 403)
    # public address
    r = c.get("/api/admin/fyrefly-cloud", environ_base={"REMOTE_ADDR": "203.0.113.5"},
              base_url="http://192.168.178.38:8448")
    assert r.status_code in (302, 401, 403)
    # a DNS name in Host (DNS rebinding) falls back to the login
    r = c.get("/api/admin/fyrefly-cloud", environ_base=LAN, base_url="http://evil.example:8448")
    assert r.status_code in (302, 401, 403)
    # a forged X-Forwarded-For with a public address is not LAN
    r = c.get("/api/admin/fyrefly-cloud", environ_base={"REMOTE_ADDR": "127.0.0.1"},
              headers={"X-Forwarded-For": "203.0.113.5"}, base_url="http://127.0.0.1:5051")
    assert r.status_code in (302, 401, 403)


def test_off_without_relay_mode(fapp, monkeypatch):  # noqa: F811
    monkeypatch.setattr(afc, "LAN_ADMIN_NO_LOGIN", False)
    c = fapp.test_client()
    r = c.get("/api/admin/fyrefly-cloud", environ_base=LAN, base_url="http://192.168.178.38:8448")
    assert r.status_code in (302, 401, 403)


def test_writes_still_need_the_console_csrf_token(fapp, relay_open):  # noqa: F811
    fapp.config["TESTING"] = False  # csrf_protect is skipped under TESTING
    try:
        c = fapp.test_client()
        base = "http://192.168.178.38:8448"
        r = c.post("/api/admin/fyrefly-cloud/alerts/x/ack", environ_base=LAN, base_url=base)
        assert r.status_code == 403
        page = c.get("/fyrefly-cloud/console", environ_base=LAN, base_url=base).get_data(as_text=True)
        import re

        token = re.search(r"window\.FFC_CSRF = \"([^\"]+)\"", page).group(1)
        r = c.post("/api/admin/fyrefly-cloud/alerts/x/ack", environ_base=LAN, base_url=base,
                   headers={"X-CSRF-Token": token})
        assert r.status_code != 403, r.data[:300]
    finally:
        fapp.config["TESTING"] = True


def test_no_cross_site_reads_of_admin_api(fapp, relay_open):  # noqa: F811
    c = fapp.test_client()
    r = c.get("/api/admin/fyrefly-cloud", environ_base=LAN, base_url="http://192.168.178.38:8448",
              headers={"Origin": "https://phonos.fyreflysystems.de"})
    assert "Access-Control-Allow-Origin" not in r.headers
    # the public API keeps its allowlist
    r = c.get("/api/cloud/v1/hello", base_url="http://192.168.178.38:8448",
              headers={"Origin": "https://phonos.fyreflysystems.de"})
    assert r.headers.get("Access-Control-Allow-Origin") == "https://phonos.fyreflysystems.de"


def test_trusted_proxy_turns_no_login_off(fapp, relay_open, monkeypatch):  # noqa: F811
    from production.config import Config

    monkeypatch.setattr(Config, "TRUST_PROXY", True, raising=False)
    c = fapp.test_client()
    r = c.get("/api/admin/fyrefly-cloud", environ_base=LAN, base_url="http://evil.example:5051",
              headers={"X-Forwarded-Host": "127.0.0.1"})
    assert r.status_code in (302, 401, 403)
    r = c.get("/api/admin/fyrefly-cloud", environ_base=LAN, base_url="http://192.168.178.38:8448")
    assert r.status_code in (302, 401, 403)


def test_actor_names_the_socket_too(fapp, relay_open):  # noqa: F811
    with fapp.test_request_context("/api/admin/fyrefly-cloud", base_url="http://127.0.0.1:5051",
                                   environ_base={"REMOTE_ADDR": "127.0.0.1"},
                                   headers={"X-Forwarded-For": "192.168.178.77"}):
        assert afc._actor() == "lan:192.168.178.77@127.0.0.1"
