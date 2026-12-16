"""A resubmitted FyreFly job waits for its forwarder instead of failing on "connection refused"."""

import socket

import pytest

from phonos_app.helpers import inprocess_runner as ip


@pytest.fixture
def port(monkeypatch):
    """A local listener; nim_url returns its URL so the guard has something real to probe."""
    import production.nim_endpoints as ne

    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    p = srv.getsockname()[1]
    monkeypatch.setattr(ne, "nim_url", lambda ids, env, default: f"http://127.0.0.1:{p}/biology/x")
    yield p
    srv.close()


def test_waits_until_the_forwarder_accepts(port):
    assert ip.wait_for_endpoint("type-9", "job-1", timeout=2.0) is True


def test_gives_up_after_the_timeout_instead_of_hanging(monkeypatch):
    import production.nim_endpoints as ne

    monkeypatch.setattr(ne, "nim_url", lambda ids, env, default: "http://127.0.0.1:1/biology/x")
    assert ip.wait_for_endpoint("type-9", "job-1", timeout=0.2) is False


def test_a_remote_endpoint_is_not_probed(monkeypatch):
    import production.nim_endpoints as ne

    monkeypatch.setattr(ne, "nim_url", lambda ids, env, default: "https://health.api.nvidia.com/v1/x")
    assert ip.wait_for_endpoint("type-9", "job-1", timeout=0.1) is True
