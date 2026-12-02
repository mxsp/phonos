"""Job agent that runs on the GPU VM next to the model container.

Started by cloud-init with: BROKER_URL, JOB_ID, AGENT_TOKEN (one job, one token).
Standard library + ``cryptography`` only; ``crypto.py`` is shipped next to it.

1. heartbeat to the relay every 30 s (the relay deletes VMs that go quiet)
2. wait for the model's /v1/health/ready (first start downloads weights)
3. fetch the job input from the relay (deleted there once the job finishes)
4. call the model on localhost, encrypt the response to the Phonos instance's key
5. upload the ciphertext; the relay then deletes this VM

On SIGTERM (Nebius sends it ~60 s before preempting a spot VM) the agent reports the
preemption so the relay can retry the job elsewhere right away.
"""
from __future__ import annotations

import json
import os
import signal
import sys
import threading
import time
import urllib.error
import urllib.request

try:
    from crypto import seal_json  # shipped next to this file on the VM
except ImportError:  # running from the package (tests / local driver)
    from .crypto import seal_json

MODEL_URL = os.environ.get("MODEL_URL", "http://127.0.0.1:8000")
HEALTH_PATH = "/v1/health/ready"


class Agent:
    def __init__(self, broker_url: str, job_id: str, token: str, model_url: str = MODEL_URL,
                 ready_timeout_s: float = 45 * 60, call_timeout_s: float = 4 * 3600, poll_s: float = 5.0):
        self.broker = broker_url.rstrip("/")
        self.job_id = job_id
        self.token = token
        self.model_url = model_url.rstrip("/")
        self.ready_timeout_s = ready_timeout_s
        self.call_timeout_s = call_timeout_s
        self.poll_s = poll_s
        self._stop = threading.Event()

    # ------------------------------------------------------------------ relay calls
    def _broker(self, method: str, path: str, body=None, timeout: float = 30):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(f"{self.broker}/agent/jobs/{self.job_id}{path}", data=data, method=method,
                                     headers={"Authorization": f"Bearer {self.token}",
                                              "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            return json.loads(raw) if raw else {}

    def _heartbeat_loop(self, stage: dict):
        while not self._stop.wait(30):
            try:
                self._broker("POST", "/heartbeat", {"stage": stage["v"]})
            except Exception:  # noqa: BLE001 - relay briefly unreachable is fine
                pass

    def report_preempted(self, *_):
        try:
            self._broker("POST", "/preempted", {}, timeout=10)
        finally:
            self._stop.set()
            sys.exit(0)

    # ------------------------------------------------------------------ model calls
    def wait_ready(self) -> None:
        deadline = time.time() + self.ready_timeout_s
        while time.time() < deadline and not self._stop.is_set():
            try:
                with urllib.request.urlopen(self.model_url + HEALTH_PATH, timeout=5) as r:
                    if r.status == 200:
                        return
            except Exception:  # noqa: BLE001
                pass
            time.sleep(self.poll_s)
        raise RuntimeError("Model container did not become ready in time.")

    def call_model(self, api_path: str, payload) -> dict:
        req = urllib.request.Request(self.model_url + api_path, data=json.dumps(payload).encode(),
                                     method="POST", headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.call_timeout_s) as resp:
                status, raw = resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            status, raw = exc.code, exc.read()
        try:
            body = json.loads(raw)
        except ValueError:
            body = raw.decode("utf-8", "replace")
        return {"status": status, "body": body}

    # ------------------------------------------------------------------ main
    def run(self) -> None:
        stage = {"v": "starting"}
        threading.Thread(target=self._heartbeat_loop, args=(stage,), daemon=True).start()
        try:
            self._broker("POST", "/heartbeat", {"stage": "starting"})
            stage["v"] = "loading-model"
            self.wait_ready()
            stage["v"] = "running"
            job = self._broker("GET", "/input")
            self._broker("POST", "/heartbeat", {"stage": "running"})
            result = self.call_model(job["api_path"], job["payload"])
            envelope = seal_json(result, job["result_pubkey"], aad=self.job_id)
            self._broker("POST", "/result", {"envelope": envelope, "model_status": result["status"]}, timeout=300)
        except Exception as exc:  # noqa: BLE001
            try:
                self._broker("POST", "/fail", {"error": str(exc)[:500]})
            except Exception:  # noqa: BLE001
                pass
            raise
        finally:
            self._stop.set()


def main() -> None:
    agent = Agent(os.environ["BROKER_URL"], os.environ["JOB_ID"], os.environ["AGENT_TOKEN"])
    signal.signal(signal.SIGTERM, agent.report_preempted)
    agent.run()


if __name__ == "__main__":
    main()
