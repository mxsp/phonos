"""models.fyreflysystems.de: run Phonos model jobs on rented EU spot GPUs.

Client API (Phonos instances): the same shape as NVIDIA's async API, so Phonos' existing
NVCF polling code works against it.

  POST /v1/<model api_path>            Authorization: Bearer pmb_…
                                       X-Phonos-Result-Key: <X25519 public key, base64url>
                                       body: the model's normal JSON request
      → 202, header NVCF-REQID: <job id>
  GET  /v2/nvcf/pexec/status/<job id>  → 202 while running
                                       → 200 {"encrypted_result": {...}}  (decrypt with the private key)
                                       → 4xx/5xx {"error": "..."} on failure
  GET  /v1/broker/offers?model=boltz2  current cheapest EU options
  GET  /v1/broker/jobs/<job id>        stage, region, GPU, cost so far

Agent API (the VM, one token per job): /agent/jobs/<id>/{heartbeat,input,result,fail,preempted}
"""
from __future__ import annotations

import json
import logging
import os
import time
from typing import Optional

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse

from .catalog import MODELS, model_for_path
from .crypto import validate_public_key
from .drivers import Driver, make_driver
from .scheduler import Scheduler
from .store import Store

logger = logging.getLogger(__name__)
MAX_BODY = 20 * 1024 * 1024


def _bearer(value: Optional[str]) -> str:
    if value and value.lower().startswith("bearer "):
        return value[7:].strip()
    return ""


def create_app(store: Optional[Store] = None, driver: Optional[Driver] = None, public_url: str = "",
               start_scheduler: bool = True) -> FastAPI:
    store = store or Store(os.environ.get("BROKER_DB", "broker.db"))
    driver = driver or make_driver()
    public_url = public_url or os.environ.get("BROKER_PUBLIC_URL", "http://127.0.0.1:8300")
    sched = Scheduler(store, driver, public_url)
    app = FastAPI(title="Phonos models broker", docs_url=None, redoc_url=None)
    app.state.store, app.state.scheduler, app.state.driver = store, sched, driver

    if start_scheduler:
        @app.on_event("startup")
        def _start():  # pragma: no cover - exercised in deployment
            sched.start()

    def client_key(authorization: Optional[str]):
        key = store.key_by_token(_bearer(authorization))
        if not key:
            raise HTTPException(401, "Invalid or missing API key.")
        return key

    def own_job(job_id: str, key):
        job = store.get(job_id)
        if not job or job["key_id"] != key["id"]:
            raise HTTPException(404, "Unknown job.")
        return job

    def agent_job(job_id: str, authorization: Optional[str]):
        job = store.check_agent_token(job_id, _bearer(authorization))
        if not job:
            raise HTTPException(403, "Bad agent token.")
        return job

    # ------------------------------------------------------------------ public
    @app.get("/healthz")
    def healthz():
        return {"ok": True, "driver": driver.name}

    @app.get("/v1/broker/offers")
    def offers(model: str, authorization: Optional[str] = Header(None)):
        client_key(authorization)
        if model not in MODELS:
            raise HTTPException(404, "Unknown model.")
        return {"model": model, "offers": sched.offers_for(model)[:5]}

    @app.get("/v1/broker/jobs/{job_id}")
    def job_info(job_id: str, authorization: Optional[str] = Header(None)):
        job = own_job(job_id, client_key(authorization))
        return {k: job[k] for k in ("id", "model", "status", "error", "attempts", "vm_region", "vm_platform",
                                    "price_per_hour", "cost_usd", "created_at", "updated_at")}

    @app.get("/v2/nvcf/pexec/status/{job_id}")
    def status(job_id: str, authorization: Optional[str] = Header(None)):
        job = own_job(job_id, client_key(authorization))
        if job["status"] == "done":
            return JSONResponse({"job": job_id, "encrypted_result": json.loads(job["result_envelope"])})
        if job["status"] == "failed":
            return JSONResponse({"job": job_id, "error": job.get("error") or "Job failed."}, status_code=502)
        return JSONResponse({"job": job_id, "status": job["status"]}, status_code=202,
                            headers={"NVCF-REQID": job_id, "NVCF-STATUS": "pending-evaluation"})

    @app.post("/v1/{api_path:path}")
    async def submit(api_path: str, request: Request, authorization: Optional[str] = Header(None),
                     x_phonos_result_key: Optional[str] = Header(None)):
        key = client_key(authorization)
        model = model_for_path(api_path)
        if not model:
            raise HTTPException(404, "This model is not available on cloud GPUs.")
        try:
            pub = validate_public_key(x_phonos_result_key or "")
        except ValueError as exc:
            raise HTTPException(400, f"X-Phonos-Result-Key: {exc}")
        raw = await request.body()
        if len(raw) > MAX_BODY:
            raise HTTPException(413, "Request too large.")
        try:
            payload = json.loads(raw or b"{}")
        except ValueError:
            raise HTTPException(400, "Body must be JSON.")
        if key["spent_usd"] >= key["budget_usd"]:
            raise HTTPException(402, "Cloud GPU budget used up for this key.")
        if store.active_count(key["id"]) >= key["max_concurrent"]:
            raise HTTPException(429, "Too many cloud jobs running for this key.")
        job_id = store.create_job(key["id"], model, payload, pub)
        return JSONResponse({"job": job_id, "status": "queued"}, status_code=202,
                            headers={"NVCF-REQID": job_id, "NVCF-STATUS": "pending-evaluation"})

    # ------------------------------------------------------------------ agent
    @app.post("/agent/jobs/{job_id}/heartbeat")
    async def heartbeat(job_id: str, request: Request, authorization: Optional[str] = Header(None)):
        job = agent_job(job_id, authorization)
        body = await request.json() if await request.body() else {}
        fields = {"last_heartbeat": time.time()}
        if body.get("stage") == "running" and job["status"] == "booting":
            fields["status"] = "running"
        store.update(job_id, **fields)
        return {"ok": True}

    @app.get("/agent/jobs/{job_id}/input")
    def agent_input(job_id: str, authorization: Optional[str] = Header(None)):
        job = agent_job(job_id, authorization)
        if job["status"] not in ("booting", "running") or job.get("input_json") is None:
            raise HTTPException(409, "Job is not runnable.")
        return {"model": job["model"], "api_path": MODELS[job["model"]]["api_path"],
                "payload": json.loads(job["input_json"]), "result_pubkey": job["result_pubkey"]}

    @app.post("/agent/jobs/{job_id}/result")
    async def agent_result(job_id: str, request: Request, authorization: Optional[str] = Header(None)):
        job = agent_job(job_id, authorization)
        body = await request.json()
        env = body.get("envelope")
        if not isinstance(env, dict) or not {"epk", "nonce", "ct"} <= set(env):
            raise HTTPException(400, "Missing envelope.")
        if job["status"] in ("done", "failed"):
            return {"ok": True}
        store.update(job_id, status="done", result_envelope=json.dumps(env), input_json=None,
                     agent_token_hash=None, error=None)
        return {"ok": True}

    @app.post("/agent/jobs/{job_id}/fail")
    async def agent_fail(job_id: str, request: Request, authorization: Optional[str] = Header(None)):
        agent_job(job_id, authorization)
        body = await request.json()
        store.update(job_id, status="failed", error=str(body.get("error") or "Agent failed")[:500],
                     input_json=None, agent_token_hash=None)
        return {"ok": True}

    @app.post("/agent/jobs/{job_id}/preempted")
    def agent_preempted(job_id: str, authorization: Optional[str] = Header(None)):
        job = agent_job(job_id, authorization)
        sched.requeue(job, "Spot VM preempted")
        return {"ok": True}

    return app


def main() -> None:  # pragma: no cover
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    uvicorn.run(create_app(), host=os.environ.get("BROKER_HOST", "127.0.0.1"),
                port=int(os.environ.get("BROKER_PORT", "8300")), proxy_headers=True)
