"""How the workers talk to NVIDIA's hosted models, and how a re-executed server spots its old jobs."""
import importlib
import os
import subprocess
import sys

import pytest

os.environ.setdefault("ENCRYPTION_KEY", "a-secure-test-key-for-dev-use-32")

from phonos_app.helpers import process_claims  # noqa: E402
from production import nim_endpoints  # noqa: E402

CLOUD = "https://health.api.nvidia.com/v1/biology/nvidia/genmol/generate"
LOCAL = "http://127.0.0.1:8000/biology/nvidia/genmol/generate"


class Reply:
    def __init__(self, status, headers=None):
        self.status_code, self.headers, self.text = status, headers or {}, ""

    def json(self):
        return {}


@pytest.fixture()
def wire(monkeypatch):
    """Answers requests.post from ``wire.replies`` and records the calls and the pauses between them."""
    class Wire:
        replies, calls, slept = [], [], []
    Wire.replies, Wire.calls, Wire.slept = [], [], []

    def post(url=None, **kw):
        Wire.calls.append({"url": url, **kw})
        return Wire.replies.pop(0)

    monkeypatch.setattr("requests.post", post)
    monkeypatch.setattr(nim_endpoints.time, "sleep", Wire.slept.append)
    return Wire


def _post(url=CLOUD, **kw):
    return nim_endpoints.post_job(url, headers={"Accept": "application/json"}, json={}, label="GenMol", **kw)


def test_hosted_call_asks_for_the_full_wait_and_outlasts_it(wire):
    wire.replies = [Reply(200)]
    assert _post(read_timeout=60).status_code == 200
    call = wire.calls[0]
    assert call["headers"]["NVCF-POLL-SECONDS"] == "300"
    assert call["timeout"][1] > 300


def test_504_is_sent_again(wire):
    wire.replies = [Reply(504), Reply(200)]
    assert _post().status_code == 200
    assert len(wire.calls) == 2


def test_lasting_504_names_the_service_not_the_input(wire):
    wire.replies = [Reply(504)] * 3
    with pytest.raises(nim_endpoints.NimServiceError, match=r"GenMol.*after 3 attempts.*504.*not the problem"):
        _post()


def test_rate_limit_waits_as_long_as_nvidia_says(wire):
    wire.replies = [Reply(429, {"Retry-After": "7"}), Reply(200)]
    _post()
    assert wire.slept == [7.0]


def test_retired_endpoint_is_not_retried(wire):
    wire.replies = [Reply(410)]
    with pytest.raises(nim_endpoints.NimServiceError, match="shut down"):
        _post()


def test_input_errors_go_back_to_the_worker(wire):
    wire.replies = [Reply(422)]
    assert _post().status_code == 422
    assert len(wire.calls) == 1


def test_self_hosted_call_is_left_alone(wire):
    wire.replies = [Reply(504)]
    assert _post(LOCAL).status_code == 504
    assert "NVCF-POLL-SECONDS" not in wire.calls[0]["headers"]
    assert wire.calls[0]["timeout"][1] >= nim_endpoints.SELF_HOSTED_READ_TIMEOUT


@pytest.mark.parametrize("url,extra", [("https://health.api.nvidia.com/v1/biology/mit/boltz2/predict", False),
                                       ("http://127.0.0.1:8000/biology/mit/boltz2/predict", True)])
def test_enhanced_boltz2_sends_extra_fields_only_to_self_hosted(wire, monkeypatch, url, extra):
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-test")
    worker = importlib.import_module("production.boltz2_enhanced_worker")
    monkeypatch.setattr(worker, "NVIDIA_BOLTZ2_URL", url)
    reply = Reply(200, {"Content-Type": "application/json"})
    wire.replies = [reply]
    worker.call_boltz2_api_enhanced([{"id": "A", "molecule_type": "protein", "sequence": "MKTAY"}])
    assert ("temperature" in wire.calls[0]["json"]) is extra


def test_hosted_boltz2_failure_is_readable(wire, monkeypatch):
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-test")
    worker = importlib.import_module("production.boltz2_worker")
    monkeypatch.setattr(worker, "NVIDIA_BOLTZ2_URL", "https://health.api.nvidia.com/v1/biology/mit/boltz2/predict")
    wire.replies = [Reply(504)] * 3
    with pytest.raises(Exception, match=r"Boltz-2.*after 3 attempts"):
        worker.call_boltz2_api([{"id": "A", "molecule_type": "protein", "sequence": "MKTAY"}])
    assert wire.calls[0]["headers"]["NVCF-POLL-SECONDS"] == "300"


@pytest.mark.skipif(not os.path.isdir("/proc"), reason="needs /proc")
def test_claim_of_the_server_replaced_by_an_in_place_restart_is_dead():
    """The in-app restart execs: same pid, same start time. The old server's claim must still count as dead."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = process_claims.__file__
    code = (
        "import importlib.util, os, sys\n"
        f"s = importlib.util.spec_from_file_location('pc', {path!r}); pc = importlib.util.module_from_spec(s)\n"
        "s.loader.exec_module(pc)\n"
        "if 'OLD' not in os.environ:\n"
        "    assert pc.owner_alive(pc.owner_token())\n"
        "    os.execve(sys.executable, [sys.executable, '-c', os.environ['CODE']], {**os.environ, 'OLD': pc.owner_token()})\n"
        "old = os.environ['OLD']; new = pc.owner_token()\n"
        "assert old.split(':')[-1] == new.split(':')[-1]\n"  # same start time, so only the image differs
        "host, pid, start = new.rsplit(':', 2)\n"
        "legacy = f\"{host}:{pid.split('/')[0]}:{start}\"\n"
        "print(pc.owner_alive(old), pc.owner_alive(legacy), pc.owner_alive(new))\n")
    out = subprocess.run([sys.executable, "-c", code], env={**os.environ, "CODE": code}, cwd=root,
                         capture_output=True, text=True, timeout=60)
    assert out.stdout.split() == ["False", "False", "True"], out.stderr
