#!/usr/bin/env python3
"""
MolMIM Molecule Generation Worker Node
Connects to NVIDIA's MolMIM NIM API for molecule generation.
Uses NVCF long-polling for async results.
"""
import argparse
import base64
import json
import time
import os
import logging
import threading
import requests
import redis
from typing import Optional, Dict, Any
from pathlib import Path

# Import from phonos production utilities
try:
    from encryption_util import canonical_dumps, decrypt, encrypt
    from node_utils import sign_message, send_job_result
    from config import Config
except ImportError:
    Config = None
    decrypt = None
    encrypt = None

# Configuration
try:
    from nim_endpoints import nim_url as _nim_url, auth_headers as _auth_headers, key_missing as _key_missing, post_read_timeout as _read_timeout
except ImportError:  # pragma: no cover - run as a package
    from production.nim_endpoints import nim_url as _nim_url, auth_headers as _auth_headers, key_missing as _key_missing, post_read_timeout as _read_timeout
NVIDIA_MOLMIM_URL = _nim_url(('molmim',), "MOLMIM_API_URL", "https://health.api.nvidia.com/v1/biology/nvidia/molmim/generate")
NVIDIA_STATUS_URL = os.getenv(
    "MOLMIM_STATUS_URL",
    "https://api.nvcf.nvidia.com/v2/nvcf/pexec/status/{task_id}"
)
try:
    from nvidia_key import NVIDIA_API_KEY  # live: env -> encrypted vault
except ImportError:  # pragma: no cover
    from production.nvidia_key import NVIDIA_API_KEY

# Worker settings
WORKER_TYPE = "molmim"
HEARTBEAT_INTERVAL = 30
NODE_CONFIG_FILE = 'node_config_molmim.json'
JOB_RESULTS_QUEUE = "queue:job_results"
WORKER_HEARTBEAT_CHANNEL = "pubsub:worker_heartbeats"

# NVCF polling settings (a queued hosted job can take 10+ minutes: same window as Boltz2/OpenFold3/Evo2)
NVCF_POLL_SECONDS = 900
NVCF_POLL_INTERVAL = 2

# Valid NVIDIA API parameter sets
VALID_ALGORITHMS = {'CMA-ES', 'SGA', 'Greedy', 'Random'}
VALID_PROPERTIES = {'QED', 'plogp'}


def _coerce_bool(value: Any, default: bool = False) -> bool:
    if value is None or value == '':
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    s = str(value).strip().lower()
    if s in ('1', 'true', 'yes', 'on'):
        return True
    if s in ('0', 'false', 'no', 'off'):
        return False
    return default


def normalize_molmim_response(api_result: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize MolMIM NIM responses into a canonical dict with list ``molecules``.

    NVIDIA MolMIM NIM returns ``molecules`` as either a JSON-encoded string
    (e.g. ``'[{"sample": "CCO", "score": 0.42}]'``) or a list of dicts, while
    self-hosted endpoints may return ``generated``. Normalize both into a list
    of dicts carrying both ``smiles`` and ``score`` (preserving ``sample`` if present).
    """
    if not isinstance(api_result, dict):
        return {'molecules': []}
    out = dict(api_result)
    raw = out.get('molecules')
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                raw = parsed
        except (TypeError, ValueError):
            raw = []
    if raw is None and 'generated' in out:
        raw = out.get('generated')
    if isinstance(raw, list):
        norm = []
        for item in raw:
            if isinstance(item, str):
                s = item.strip()
                if s:
                    norm.append({'smiles': s, 'score': None})
            elif isinstance(item, dict):
                entry = dict(item)
                smi_val = entry.get('smiles') or entry.get('sample') or entry.get('smi') or ''
                if smi_val:
                    entry['smiles'] = str(smi_val).strip()
                norm.append(entry)
        out['molecules'] = norm
    elif 'molecules' not in out:
        out['molecules'] = []
    return out

logger = logging.getLogger(__name__)
WORKER_BASE_DIR = Path(__file__).resolve().parent
PRIVATE_KEY_FILE = "node_private_key.pem"


def _resolve_runtime_path(path_value: str) -> Path:
    candidate = Path(path_value)
    if candidate.is_absolute():
        return candidate
    return WORKER_BASE_DIR / candidate


def _load_private_key(config_private_key: Optional[str], arg_private_key: Optional[str]) -> Optional[str]:
    if arg_private_key:
        return arg_private_key
    if config_private_key:
        return config_private_key
    env_key = os.environ.get("NODE_PRIVATE_KEY", "").strip()
    if env_key:
        return env_key

    key_path = _resolve_runtime_path(PRIVATE_KEY_FILE)
    if key_path.exists():
        try:
            return key_path.read_text(encoding='utf-8')
        except Exception as e:
            logger.warning(f"Could not read private key file {key_path}: {e}")
    try:
        from local_worker_keys import load_local_worker_private_key
        return load_local_worker_private_key()
    except Exception:
        return None


def get_job_queue_key(org_id: Optional[int] = None) -> str:
    if org_id:
        return f"queue:job:{WORKER_TYPE}:org:{org_id}"
    return f"queue:job:{WORKER_TYPE}"


def get_redis_connection(decode_responses: bool = False):
    if Config:
        return redis.Redis(
            host=Config.REDIS_HOST,
            port=Config.REDIS_PORT,
            db=Config.REDIS_DB,
            password=getattr(Config, 'REDIS_PASSWORD', None),
            decode_responses=decode_responses
        )
    return redis.Redis(
        host=os.getenv('REDIS_HOST', 'localhost'),
        port=int(os.getenv('REDIS_PORT', 6379)),
        db=int(os.getenv('REDIS_DB', 0)),
        password=os.getenv('REDIS_PASSWORD'),
        decode_responses=decode_responses
    )


def setup_logging(worker_id: str):
    logging.basicConfig(
        level=logging.DEBUG,
        format=f'%(asctime)s - [%(levelname)s] - {worker_id} (molmim) - %(message)s',
        handlers=[
            logging.FileHandler(f'molmim_worker_{worker_id}.log'),
            logging.StreamHandler()
        ],
        force=True
    )
    return logging.getLogger(__name__)


def poll_nvcf_status(task_id: str, headers: dict) -> Dict[str, Any]:
    status_url = NVIDIA_STATUS_URL.format(task_id=task_id)
    start_time = time.time()

    while time.time() - start_time < NVCF_POLL_SECONDS:
        try:
            response = requests.get(status_url, headers=headers, timeout=30)

            if response.status_code == 200:
                content_type = response.headers.get("Content-Type", "")
                if "application/json" in content_type:
                    return response.json()
                else:
                    return {"raw_output": response.text[:50000]}

            elif response.status_code == 202:
                time.sleep(NVCF_POLL_INTERVAL)
                continue

            elif response.status_code == 404:
                raise Exception(f"Task {task_id} not found")

            else:
                raise Exception(f"Status check error: {response.status_code}")

        except requests.exceptions.Timeout:
            time.sleep(NVCF_POLL_INTERVAL)
            continue

    raise Exception(f"Task {task_id} timed out after {NVCF_POLL_SECONDS} seconds")


def call_molmim_api(params: dict) -> Dict[str, Any]:
    """
    Call NVIDIA MolMIM NIM API for molecule generation.

    Params follow exact NVIDIA API spec:
        smi: Input SMILES (required)
        num_molecules: 1-100 (default 10)
        algorithm: CMA-ES, SGA, Greedy, Random (default CMA-ES)
        property_name: QED, plogp (default QED)
        minimize: bool (default false)
        min_similarity: 0.0-1.0 (default 0.3)
        iterations: 1-100 (default 10)
        particles: 1-200 (default 30)
    """
    if _key_missing(NVIDIA_MOLMIM_URL, NVIDIA_API_KEY):
        raise RuntimeError("NVIDIA_API_KEY is not configured")

    headers = {
        **_auth_headers(NVIDIA_MOLMIM_URL, NVIDIA_API_KEY),
        "Content-Type": "application/json",
        "Accept": "application/json"
    }

    smi = params.get('smi', '')
    algorithm = params.get('algorithm', 'CMA-ES')
    if algorithm not in VALID_ALGORITHMS:
        algorithm = 'CMA-ES'
    property_name_raw = str(params.get('property_name', 'QED') or 'QED').strip()
    if property_name_raw.lower() == 'plogp':
        property_name = 'plogp'
    elif property_name_raw.upper() == 'QED':
        property_name = 'QED'
    else:
        property_name = 'QED'

    try:
        min_similarity = float(params.get('min_similarity', 0.3))
        min_similarity = max(0.0, min(min_similarity, 1.0))
    except (TypeError, ValueError):
        min_similarity = 0.3

    try:
        scaled_radius = float(params.get('scaled_radius', 1.0))
        scaled_radius = max(0.0, min(scaled_radius, 2.0))
    except (TypeError, ValueError):
        scaled_radius = 1.0

    payload = {
        "smi": smi,
        "num_molecules": min(max(1, int(float(params.get('num_molecules', 10)))), 100),
        "algorithm": algorithm,
        "property_name": property_name,
        "minimize": _coerce_bool(params.get('minimize', False), False),
        "min_similarity": min_similarity,
        "scaled_radius": scaled_radius,
        "iterations": min(max(1, int(float(params.get('iterations', 10)))), 100),
        "particles": min(max(1, int(float(params.get('particles', 30)))), 200),
    }

    response = requests.post(
        url=NVIDIA_MOLMIM_URL,
        headers=headers,
        json=payload,
        timeout=_read_timeout(NVIDIA_MOLMIM_URL, 120)
    )

    if response.status_code == 200:
        content_type = response.headers.get("Content-Type", "")
        if "application/json" in content_type:
            return response.json()
        else:
            return {"raw_output": response.text}

    elif response.status_code == 202:
        nvcf_reqid = response.headers.get("NVCF-REQID")
        if not nvcf_reqid:
            raise Exception("MolMIM 202 response missing NVCF-REQID")
        logger.info(f"MolMIM async task started: {nvcf_reqid}")
        return poll_nvcf_status(nvcf_reqid, headers)

    else:
        raise Exception(f"MolMIM API error: {response.status_code} - {response.text[:500]}")


def process_molmim_job(job: Dict, worker_id: str) -> Dict[str, Any]:
    job_id = job.get('job_id', 'unknown')
    result = {
        'job_id': job_id,
        'status': 'error',
        'model_used': WORKER_TYPE,
        'worker_id': worker_id
    }

    start_time = time.time()

    try:
        params = job.get('params', {})
        smi = params.get('smi', '').strip()

        if not smi:
            result['message'] = "No SMILES string provided (smi is required)"
            return result

        if len(smi) > 2000:
            result['message'] = f"SMILES string too long: {len(smi)} chars (max 2000)"
            return result

        logger.info(f"Job {job_id}: Generating molecules from SMILES ({len(smi)} chars)")

        api_result = normalize_molmim_response(call_molmim_api(params))

        execution_time = time.time() - start_time

        # Format canonical JSON output (ensure .json extension rather than writing JSON into .smi)
        output_content = json.dumps(api_result, indent=2)
        output_path = job.get('output_path', '')
        raw_filename = os.path.basename(output_path) if output_path else f"{job_id}.json"
        if raw_filename.lower().endswith('.smi'):
            output_filename = raw_filename[:-4] + '.json'
        else:
            output_filename = raw_filename

        output_content_b64 = base64.b64encode(output_content.encode('utf-8')).decode('utf-8')

        molecules = api_result.get('molecules', [])
        num_molecules = len(molecules) if isinstance(molecules, list) else 0

        # Also emit a clean .smi sidecar artifact for direct cheminformatics / chaining use
        artifacts = []
        smi_lines = []
        for idx, mol in enumerate(molecules if isinstance(molecules, list) else [], start=1):
            if isinstance(mol, dict):
                s = str(mol.get('smiles') or mol.get('sample') or '').strip()
                if s:
                    score = mol.get('score')
                    label = f"mol_{idx}" if score is None else f"mol_{idx}_score_{score}"
                    smi_lines.append(f"{s}\t{label}")
        if smi_lines:
            smi_text = "\n".join(smi_lines) + "\n"
            artifacts.append({
                'filename': f"{job_id}_molecules.smi",
                'display_name': f"Generated SMILES ({len(smi_lines)} molecules)",
                'type': 'output',
                'content': base64.b64encode(smi_text.encode('utf-8')).decode('utf-8'),
            })

        result.update({
            'status': 'success',
            'execution_time': execution_time,
            'output_file_content': output_content_b64,
            'output_filename': output_filename,
            'num_molecules_generated': num_molecules,
            'artifacts': artifacts,
            'message': None
        })

        logger.info(f"Job {job_id}: Completed in {execution_time:.2f}s, generated {num_molecules} molecules")

    except requests.exceptions.Timeout:
        result['message'] = "MolMIM API request timed out"
        result['execution_time'] = time.time() - start_time
        logger.error(f"Job {job_id}: API timeout")
    except requests.exceptions.RequestException as e:
        result['message'] = f"Network error: {str(e)}"
        result['execution_time'] = time.time() - start_time
        logger.error(f"Job {job_id}: Network error - {e}")
    except Exception as e:
        result['message'] = f"Error: {str(e)}"
        result['execution_time'] = time.time() - start_time
        logger.error(f"Job {job_id}: Error - {e}", exc_info=True)

    return result


def send_heartbeat(worker_id: str, private_key: str, stop_event: threading.Event):
    logger.info("Heartbeat thread started.")
    try:
        r = get_redis_connection()
        while not stop_event.wait(HEARTBEAT_INTERVAL):
            try:
                r.ping()
                heartbeat_data = {
                    'worker_id': worker_id,
                    'worker_type': WORKER_TYPE,
                    'timestamp': time.time()
                }
                if private_key and canonical_dumps:
                    payload_bytes = canonical_dumps(heartbeat_data).encode('utf-8')
                    signature = sign_message(private_key, payload_bytes)
                    if signature:
                        signed_message = {'payload': heartbeat_data, 'signature': signature}
                        r.publish(WORKER_HEARTBEAT_CHANNEL, json.dumps(signed_message))
                else:
                    r.publish(WORKER_HEARTBEAT_CHANNEL, json.dumps(heartbeat_data))
            except Exception as e:
                logger.warning(f"Could not send heartbeat: {e}")
        logger.info("Heartbeat thread stopping.")
    except Exception as e:
        logger.critical(f"Heartbeat thread fatal error: {e}", exc_info=True)


def worker_loop(worker_id: str, private_key: Optional[str], organization_id: Optional[int], stop_event: threading.Event):
    r = get_redis_connection(decode_responses=False)
    r_text = get_redis_connection(decode_responses=True)
    job_queue = get_job_queue_key(organization_id)

    logger.info(f"MolMIM worker started. Listening on queue: {job_queue}")

    while not stop_event.is_set():
        try:
            job_payload = r.brpop(job_queue, timeout=1)
            if not job_payload:
                continue

            _, encrypted_data = job_payload

            if decrypt and isinstance(encrypted_data, bytes):
                try:
                    decrypted = decrypt(encrypted_data)
                    job_data = decrypted.decode('utf-8') if decrypted else encrypted_data.decode('utf-8')
                except Exception as e:
                    logger.warning(f"Decryption failed, trying as plain text: {e}")
                    job_data = encrypted_data.decode('utf-8') if isinstance(encrypted_data, bytes) else encrypted_data
            else:
                job_data = encrypted_data.decode('utf-8') if isinstance(encrypted_data, bytes) else encrypted_data

            job = json.loads(job_data)
            job_id = job.get('job_id', 'unknown')
            logger.info(f"Received job: {job_id}")

            result = process_molmim_job(job, worker_id)

            if send_job_result:
                send_job_result(result, private_key, r)
            else:
                result_json = json.dumps(result)
                if encrypt:
                    r.lpush(JOB_RESULTS_QUEUE, encrypt(result_json.encode('utf-8')))
                else:
                    r_text.lpush(JOB_RESULTS_QUEUE, result_json)

            logger.info(f"Job {job_id} completed with status: {result['status']}")

        except json.JSONDecodeError as e:
            logger.error(f"Invalid job JSON: {e}")
        except Exception as e:
            logger.error(f"Worker loop error: {e}", exc_info=True)
            time.sleep(1)

    logger.info("Worker loop stopped.")


def load_node_config() -> Dict:
    config_path = _resolve_runtime_path(NODE_CONFIG_FILE)
    if config_path.exists():
        try:
            with open(config_path, encoding='utf-8') as f:
                return json.load(f)
        except Exception as e:
            logger.error(f"Error loading node config: {e}")
    return {}


def main():
    parser = argparse.ArgumentParser(description='MolMIM Worker Node')
    parser.add_argument('--worker-id', type=str, default=None, help='Worker ID (auto-generated if not provided)')
    parser.add_argument('--private-key', type=str, default=None, help='Private key for signing heartbeats')
    parser.add_argument('--org-id', type=int, default=None, help='Organization ID for job queue filtering')
    parser.add_argument('--test', action='store_true', help='Run a test generation and exit')
    args = parser.parse_args()

    if args.test:
        print("Running MolMIM test generation (Aspirin SMILES)...")
        test_params = {
            'smi': 'CC(=O)Oc1ccccc1C(=O)O',
            'num_molecules': 3,
            'algorithm': 'CMA-ES',
            'property_name': 'QED',
            'minimize': False,
            'min_similarity': 0.3,
            'iterations': 5,
            'particles': 10,
        }
        try:
            result = call_molmim_api(test_params)
            print(f"Test successful! Generated {len(result.get('molecules', []))} molecules")
            print(json.dumps(result, indent=2)[:1000])
        except Exception as e:
            print(f"Test failed: {e}")
        return

    # Load config and setup
    node_config = load_node_config()
    worker_id = args.worker_id or node_config.get('worker_id') or f"{WORKER_TYPE}-worker-1"
    private_key = _load_private_key(node_config.get('private_key'), args.private_key)
    org_id = args.org_id or node_config.get('org_id')

    global logger
    logger = setup_logging(worker_id)
    logger.info(f"Starting MolMIM worker: {worker_id}")

    stop_event = threading.Event()

    heartbeat_thread = threading.Thread(
        target=send_heartbeat,
        args=(worker_id, private_key, stop_event),
        daemon=True
    )
    heartbeat_thread.start()

    try:
        worker_loop(worker_id, private_key, org_id, stop_event)
    except KeyboardInterrupt:
        logger.info("Received KeyboardInterrupt. Shutting down...")
    finally:
        stop_event.set()
        heartbeat_thread.join(timeout=5)
        logger.info("MolMIM worker shut down.")


if __name__ == '__main__':
    main()
