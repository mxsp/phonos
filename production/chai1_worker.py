#!/usr/bin/env python3
"""Chai-1 biomolecular complex structure worker.

Runs built-in Chai-1 jobs against the configured endpoint (local Model Library,
FyreFly Cloud GPU/CPU forwarder or another compatible server).
"""
from __future__ import annotations

import base64
import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import requests
import redis

try:
    from encryption_util import canonical_dumps, decrypt, encrypt
    from node_utils import sign_message, send_job_result
    from config import Config
except ImportError:  # pragma: no cover - package import
    Config = None
    decrypt = None
    encrypt = None

try:
    from nim_endpoints import nim_url as _nim_url, auth_headers as _auth_headers, key_missing as _key_missing, post_job as _post_job, post_read_timeout as _read_timeout
except ImportError:  # pragma: no cover
    from production.nim_endpoints import nim_url as _nim_url, auth_headers as _auth_headers, key_missing as _key_missing, post_job as _post_job, post_read_timeout as _read_timeout

CHAI1_DEFAULT_URL = "https://health.api.nvidia.com/v1/biology/chaidiscovery/chai1/predict"
NVIDIA_CHAI1_URL = _nim_url(("chai1",), "CHAI1_API_URL", CHAI1_DEFAULT_URL)
NVIDIA_STATUS_URL = os.getenv("CHAI1_STATUS_URL", "https://api.nvcf.nvidia.com/v2/nvcf/pexec/status/{task_id}")

try:
    from nvidia_key import NVIDIA_API_KEY
except ImportError:  # pragma: no cover
    from production.nvidia_key import NVIDIA_API_KEY

WORKER_TYPE = "chai1"
JOB_RESULTS_QUEUE = "queue:job_results"
MAX_SEQUENCE_LENGTH = 1500

logger = logging.getLogger(__name__)
WORKER_BASE_DIR = Path(__file__).resolve().parent
PRIVATE_KEY_FILE = "node_private_key.pem"


def _resolve_runtime_path(path_value: str) -> Path:
    candidate = Path(path_value)
    return candidate if candidate.is_absolute() else WORKER_BASE_DIR / candidate


def _load_private_key(config_private_key: Optional[str]) -> Optional[str]:
    if config_private_key:
        return config_private_key
    env_key = os.environ.get("NODE_PRIVATE_KEY", "").strip()
    if env_key:
        return env_key
    key_path = _resolve_runtime_path(PRIVATE_KEY_FILE)
    if key_path.exists():
        try:
            return key_path.read_text(encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not read private key file %s: %s", key_path, exc)
    try:
        from local_worker_keys import load_local_worker_private_key

        return load_local_worker_private_key()
    except Exception:  # noqa: BLE001
        return None


def get_job_queue_key(org_id: Optional[int] = None) -> str:
    if org_id:
        return f"queue:job:{WORKER_TYPE}:org:{org_id}"
    return f"queue:job:{WORKER_TYPE}"


def get_redis_connection(decode_responses: bool = False):
    if Config:
        return redis.Redis(host=Config.REDIS_HOST, port=Config.REDIS_PORT, db=Config.REDIS_DB,
                           password=getattr(Config, "REDIS_PASSWORD", None), decode_responses=decode_responses)
    return redis.Redis(host=os.getenv("REDIS_HOST", "localhost"), port=int(os.getenv("REDIS_PORT", 6379)),
                       db=int(os.getenv("REDIS_DB", 0)), password=os.getenv("REDIS_PASSWORD"),
                       decode_responses=decode_responses)


def setup_logging(worker_id: str):
    logging.basicConfig(
        level=logging.DEBUG,
        format=f"%(asctime)s - [%(levelname)s] - {worker_id} (chai1) - %(message)s",
        handlers=[logging.FileHandler(f"chai1_worker_{worker_id}.log"), logging.StreamHandler()],
        force=True,
    )
    return logging.getLogger(__name__)


def call_chai1_api(payload: Dict[str, Any]) -> Dict[str, Any]:
    if _key_missing(NVIDIA_CHAI1_URL, NVIDIA_API_KEY):
        raise RuntimeError("NVIDIA_API_KEY is not configured")
    headers = {
        **_auth_headers(NVIDIA_CHAI1_URL, NVIDIA_API_KEY),
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    starts = time.time()
    response = _post_job(NVIDIA_CHAI1_URL, headers=headers, json=payload, label="Chai-1")
    if response.status_code == 200:
        ctype = response.headers.get("Content-Type", "")
        return response.json() if "application/json" in ctype else {"structure": response.text}
    if response.status_code == 202:
        task_id = response.headers.get("NVCF-REQID") or response.headers.get("X-Request-Id")
        if not task_id:
            raise RuntimeError("Chai-1 async response missing task id")
        status_url = NVIDIA_STATUS_URL.format(task_id=task_id)
        while time.time() - starts < 7200:
            res = requests.get(status_url, headers=headers, timeout=30)
            if res.status_code == 200:
                ctype = res.headers.get("Content-Type", "")
                return res.json() if "application/json" in ctype else {"structure": res.text}
            if res.status_code in (202, 504):
                time.sleep(5)
                continue
            raise RuntimeError(f"Chai-1 status error: {res.status_code} - {res.text[:300]}")
        raise RuntimeError("Chai-1 async task timed out")
    raise RuntimeError(f"Chai-1 API error: {response.status_code} - {response.text[:500]}")


def _extract_structure(api_result: Dict[str, Any]) -> str:
    if not isinstance(api_result, dict):
        return ""
    structures = api_result.get("structures")
    if isinstance(structures, list):
        for entry in structures:
            if isinstance(entry, dict):
                for key in ("structure", "cif", "cif_content", "content", "pdb", "pdb_content"):
                    val = entry.get(key)
                    if isinstance(val, str) and val.strip():
                        return val
            elif isinstance(entry, str) and entry.strip():
                return entry
    for key in ("structure", "cif", "cif_content", "output", "content"):
        val = api_result.get(key)
        if isinstance(val, str) and val.strip():
            return val
    return ""


def process_chai1_job(job: Dict, worker_id: str) -> Dict[str, Any]:
    job_id = job.get("job_id", "unknown")
    result = {"job_id": job_id, "status": "error", "model_used": "chai1", "worker_id": worker_id}
    started = time.time()
    try:
        params = job.get("params", {}) or {}
        sequence = str(params.get("sequence") or params.get("protein_sequence") or "").strip()
        if not sequence:
            result["message"] = "No protein sequence provided"
            return result
        payload: Dict[str, Any] = {"sequence": sequence}
        for key in ("additional_chains", "ligand_smiles", "num_trunk_recycles", "num_diffn_timesteps", "seed"):
            val = params.get(key)
            if val not in (None, ""):
                payload[key] = val
        api_result = call_chai1_api(payload)
        structure = _extract_structure(api_result)
        if not structure:
            raise RuntimeError("Chai-1 response does not contain structure data")
        execution_time = time.time() - started
        output_path = job.get("output_path", "")
        output_filename = os.path.basename(output_path) if output_path else f"{job_id}.cif"
        if not output_filename.lower().endswith((".cif", ".mmcif")):
            output_filename = os.path.splitext(output_filename)[0] + ".cif"
        result.update({
            "status": "success",
            "execution_time": execution_time,
            "output_file_content": base64.b64encode(structure.encode("utf-8")).decode("utf-8"),
            "output_filename": output_filename,
            "structure_content": base64.b64encode(structure.encode("utf-8")).decode("utf-8"),
            "structure_filename": output_filename,
            "structure_format": "cif",
            "scores": api_result.get("scores", []),
            "message": None,
        })
        logger.info("Job %s: Chai-1 structure prediction completed in %.2fs", job_id, execution_time)
    except requests.exceptions.Timeout:
        result["message"] = "Chai-1 API request timed out"
        result["execution_time"] = time.time() - started
    except requests.exceptions.RequestException as exc:
        result["message"] = f"Network error: {exc}"
        result["execution_time"] = time.time() - started
    except Exception as exc:  # noqa: BLE001
        result["message"] = f"Error: {exc}"
        result["execution_time"] = time.time() - started
        logger.error("Job %s: Chai-1 error: %s", job_id, exc, exc_info=True)
    return result
