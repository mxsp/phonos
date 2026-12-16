"""Bring-Your-Own-Model (BYOM) & Custom Endpoint Execution Engine.

Supports 5 execution protocols for user-registered models in ``user_models``:
  1. ``direct_http``    — POST JSON directly to any REST/FastAPI/Flask model server
  2. ``nvidia_nim``     — POST to NVIDIA NIM / BioNeMo (cloud or local), including 202 async NVCF polling
  3. ``openai_compat``  — POST to OpenAI-compatible ``/chat/completions`` (Ollama, vLLM, BioMistral, OpenAI)
  4. ``huggingface``    — POST to Hugging Face Inference / Dedicated Endpoints
  5. ``webhook_bridge`` — Queue in ``external_job_queue`` for pull/callback workers

Outputs (PDB, mmCIF, SDF, MOL2, FASTA, SMILES, JSON) are auto-detected, persisted
into ``Config.JOB_OUTPUT_DIR``, recorded on ``jobs``, and broadcast live via Socket.IO.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
import urllib.parse
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import requests
from config import Config

from . import data_crypto
from .model_providers import resolve_nvidia_api_key, validate_endpoint_url

logger = logging.getLogger(__name__)

CUSTOM_KEY_LABEL = "phonos.custom_model_endpoint_key"
ALLOWED_ENDPOINT_MODES = ("direct_http", "nvidia_nim", "openai_compat", "huggingface", "webhook_bridge")
ALLOWED_AUTH_TYPES = ("none", "bearer", "x-api-key", "custom_header")
FORBIDDEN_CUSTOM_HEADERS = {"host", "cookie", "content-length", "transfer-encoding", "connection"}

_BYOM_SCHEMA_READY = False


def ensure_byom_schema(db) -> None:
    """Idempotently add BYOM endpoint execution columns to ``user_models``."""
    try:
        db.execute("SELECT endpoint_mode FROM user_models LIMIT 1")
        return
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
    alter_stmts = (
        "ALTER TABLE user_models ADD COLUMN endpoint_mode TEXT DEFAULT 'direct_http'",
        "ALTER TABLE user_models ADD COLUMN auth_type TEXT DEFAULT 'none'",
        "ALTER TABLE user_models ADD COLUMN auth_header_name TEXT DEFAULT 'Authorization'",
        "ALTER TABLE user_models ADD COLUMN upstream_api_key_enc TEXT DEFAULT ''",
        "ALTER TABLE user_models ADD COLUMN custom_headers_json TEXT DEFAULT '{}'",
        "ALTER TABLE user_models ADD COLUMN request_template_json TEXT DEFAULT ''",
        "ALTER TABLE user_models ADD COLUMN response_output_path TEXT DEFAULT ''",
        "ALTER TABLE user_models ADD COLUMN upstream_model_name TEXT DEFAULT ''",
    )
    for sql in alter_stmts:
        try:
            db.execute(sql)
            db.commit()
        except Exception:
            try:
                db.rollback()
            except Exception:
                pass
    _BYOM_SCHEMA_READY = True


def seal_endpoint_key(raw_key: Optional[str]) -> str:
    val = (raw_key or "").strip()
    return data_crypto.seal(CUSTOM_KEY_LABEL, val) if val else ""


def open_endpoint_key(enc_key: Optional[str]) -> str:
    if not enc_key:
        return ""
    try:
        return data_crypto.unseal(CUSTOM_KEY_LABEL, enc_key) or ""
    except Exception:
        return ""


def sanitize_custom_headers(raw_headers: Any) -> Dict[str, str]:
    if isinstance(raw_headers, str):
        raw_headers = raw_headers.strip()
        if not raw_headers:
            return {}
        try:
            raw_headers = json.loads(raw_headers)
        except Exception as exc:
            raise ValueError(f"custom_headers must be valid JSON object: {exc}") from exc
    if not isinstance(raw_headers, dict):
        return {}
    cleaned: Dict[str, str] = {}
    for k, v in raw_headers.items():
        ks = str(k).strip()
        if not ks or ks.lower() in FORBIDDEN_CUSTOM_HEADERS or "\r" in ks or "\n" in ks:
            continue
        vs = str(v).strip()
        if "\r" in vs or "\n" in vs:
            continue
        cleaned[ks[:80]] = vs[:500]
    return cleaned


MAX_FILE_INPUT_BYTES = 5 * 1024 * 1024


def plain_sequence(text: str) -> str:
    """Residues of the first record of a pasted sequence (FASTA header lines and whitespace removed)."""
    lines = [ln.strip() for ln in str(text or "").splitlines() if ln.strip()]
    seq = []
    for i, ln in enumerate(lines):
        if ln.startswith(">"):
            if seq:
                break  # a second record: the form field takes one chain
            continue
        seq.append(ln)
    return "".join(seq)


def _coerce_bool_value(value: Any, default: Optional[bool] = None) -> Optional[bool]:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    s = str(value).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off"):
        return False
    return default


def coerce_schema_inputs(model_row: Dict[str, Any], input_data: Dict[str, Any]) -> Dict[str, Any]:
    """Coerce stringified form values to native JSON types declared in ``input_schema``.

    HTML forms and query payloads frequently pass numbers and booleans as strings
    (e.g. ``"false"``, ``"50"``). In Python containers doing ``bool(body.get(...))``,
    ``bool("false")`` silently evaluates to ``True``. Coercing by ``input_schema``
    prevents 422 errors and inverted boolean flags across all self-hosted models.
    """
    raw_schema = model_row.get("input_schema") or []
    if isinstance(raw_schema, str):
        try:
            raw_schema = json.loads(raw_schema)
        except ValueError:
            raw_schema = []
    out = dict(input_data or {})
    if not isinstance(raw_schema, list):
        return out

    for field in raw_schema:
        if not isinstance(field, dict):
            continue
        name = field.get("name")
        if not name or name not in out:
            continue
        ftype = str(field.get("type") or "").strip().lower()
        val = out[name]
        if ftype in ("boolean", "bool", "checkbox"):
            coerced = _coerce_bool_value(val, default=None)
            if coerced is None:
                out.pop(name, None)
            else:
                out[name] = coerced
        elif ftype in ("number", "integer", "int", "float", "range"):
            if val is None or (isinstance(val, str) and not val.strip()):
                out.pop(name, None)
            elif isinstance(val, bool):
                out[name] = int(val)
            elif isinstance(val, str):
                s = val.strip()
                try:
                    num = float(s)
                    if ftype in ("integer", "int") or (num.is_integer() and "." not in s and "e" not in s.lower()):
                        out[name] = int(num)
                    else:
                        out[name] = num
                except ValueError:
                    pass
        elif ftype in ("array", "list", "object", "json"):
            if isinstance(val, str):
                s = val.strip()
                if not s:
                    out.pop(name, None)
                else:
                    try:
                        out[name] = json.loads(s)
                    except ValueError:
                        pass
    return out


_SIDECAR_BLOB_KEYS = {
    "structure", "structures", "pdb", "pdbs", "packed_pdbs", "cif", "mmcif", "sdf",
    "mfasta", "fasta", "ligand_positions", "protein", "input_pdb",
    "pae", "raw_output",
}


def _extract_sidecar_metadata(body: Any, out_path: str) -> Dict[str, Any]:
    """Preserve structured sibling metadata (confidences, scores, ensemble stats, physicality)
    when ``response_output_path`` extracts a single primary text artifact."""
    if not out_path or not isinstance(body, dict):
        return {}
    root_key = out_path.strip().split(".")[0]
    meta: Dict[str, Any] = {}
    for k, v in body.items():
        if k == root_key:
            if isinstance(v, list):
                meta[f"{k}_count"] = len(v)
            continue
        if k in _SIDECAR_BLOB_KEYS:
            if isinstance(v, list):
                meta[f"{k}_count"] = len(v)
            continue
        if isinstance(v, str) and len(v) > 2000:
            continue
        meta[k] = v
    return meta


def resolve_file_inputs(db, model_row: Dict[str, Any], input_data: Dict[str, Any], project_id: Any) -> Dict[str, Any]:
    """Replace ``file`` fields (a project file id from the form) with that file's text.

    Only files of the job's own project can be read: an id from another project is refused, so a custom
    model can never be used to read someone else's data.
    """
    schema = model_row.get("input_schema") or []
    if isinstance(schema, str):
        try:
            schema = json.loads(schema)
        except ValueError:
            schema = []
    out = dict(input_data or {})
    for field in schema:
        if isinstance(field, dict) and field.get("type") == "sequence" and isinstance(out.get(field.get("name")), str):
            out[field["name"]] = plain_sequence(out[field["name"]])
        if isinstance(field, dict) and field.get("name") == "sequences" and isinstance(out.get("sequences"), str):
            lines = [ln.strip() for ln in out["sequences"].splitlines() if ln.strip() and not ln.strip().startswith(">")]
            out["sequences"] = lines or None
        if not isinstance(field, dict) or field.get("type") != "file":
            continue
        name = field.get("name")
        value = out.get(name)
        if value in (None, ""):
            continue
        label = field.get("label") or name
        try:
            file_id = int(value)
        except (TypeError, ValueError):
            raise ValueError(f"{label}: choose a file from the project.") from None
        row = db.execute("SELECT name, path, size FROM files WHERE id = %s AND project_id = %s",
                         (file_id, project_id)).fetchone()
        if not row:
            raise ValueError(f"{label}: that file is not part of this project.")
        path = row["path"] if not isinstance(row, (tuple, list)) else row[1]
        fname = row["name"] if not isinstance(row, (tuple, list)) else row[0]
        if not path or not os.path.isfile(path):
            raise ValueError(f"{label}: {fname} is missing on the server.")
        if os.path.getsize(path) > MAX_FILE_INPUT_BYTES:
            raise ValueError(f"{label}: {fname} is larger than {MAX_FILE_INPUT_BYTES // (1024 * 1024)} MB.")
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            out[name] = fh.read()
    return out


def _extract_dot_path(data: Any, path_expr: str) -> Any:
    if not path_expr or data is None:
        return data
    cur = data
    for part in path_expr.strip().split("."):
        if cur is None:
            return None
        if isinstance(cur, list) and part.isdigit():
            idx = int(part)
            cur = cur[idx] if 0 <= idx < len(cur) else None
        elif isinstance(cur, dict):
            cur = cur.get(part)
        else:
            return None
    return cur


def _fasta_text(seq: str, name: str = "sequence") -> str:
    """A bare sequence is not a FASTA file: add the header line."""
    seq = seq.strip()
    return seq if seq.startswith(">") else f">{name}\n{seq}\n"


def _detect_bio_payload(raw_value: Any, preferred_ext: str = "json") -> Tuple[str, str]:
    """Return ``(content_text, file_extension)`` from an endpoint response."""
    pref = (preferred_ext or "json").strip().lstrip(".").lower()

    if isinstance(raw_value, dict):
        # Auto-inspect well-known structure/sequence keys in response dicts
        for candidate_key, ext in (
            ("pdb", "pdb"),
            ("pdb_text", "pdb"),
            ("pdb_string", "pdb"),
            ("structure_pdb", "pdb"),
            ("cif", "cif"),
            ("mmcif", "cif"),
            ("structure_cif", "cif"),
            ("sdf", "sdf"),
            ("mol", "sdf"),
            ("mfasta", "fasta"),
            ("fasta", "fasta"),
            ("sequence", "fasta"),
            ("dna", "fasta"),
        ):
            val = raw_value.get(candidate_key)
            if isinstance(val, str) and len(val.strip()) > 10:
                return (_fasta_text(val, candidate_key) if ext == "fasta" else val), ext
        # ESMFold / OmegaFold / AlphaFold2 / RFdiffusion / BioEmu-2 style pdbs array
        pdbs = raw_value.get("pdbs")
        if isinstance(pdbs, list) and pdbs and isinstance(pdbs[0], str) and len(pdbs[0].strip()) > 10:
            return pdbs[0], "pdb"
        # Boltz-2 / OpenFold style structures array
        structures = raw_value.get("structures")
        if isinstance(structures, list) and structures and isinstance(structures[0], dict):
            s0 = structures[0]
            if isinstance(s0.get("structure"), str):
                fmt = str(s0.get("format") or "cif").lower()
                return s0["structure"], ("pdb" if "pdb" in fmt else "cif")
        return json.dumps(raw_value, indent=2), "json"

    if isinstance(raw_value, str):
        stripped = raw_value.lstrip()
        if stripped.startswith(("HEADER", "ATOM  ", "HETATM", "MODEL ")):
            return raw_value, "pdb"
        if stripped.startswith("data_") or "_atom_site." in stripped[:1000]:
            return raw_value, "cif"
        if "V2000" in stripped[:500] or "V3000" in stripped[:500] or stripped.endswith("$$$$"):
            return raw_value, "sdf"
        if stripped.startswith(">"):
            return raw_value, "fasta"
        if pref in ("fasta", "fa"):
            return _fasta_text(raw_value), "fasta"
        if pref in ("pdb", "cif", "mmcif", "sdf", "mol2", "fasta", "txt", "csv"):
            return raw_value, ("cif" if pref == "mmcif" else pref)
        try:
            parsed = json.loads(raw_value)
            return json.dumps(parsed, indent=2), "json"
        except Exception:
            return raw_value, (pref if pref != "json" else "txt")

    return json.dumps(raw_value, indent=2), "json"


def _render_request_template(template_str: str, input_data: Dict[str, Any], model_row: Dict[str, Any], job_id: str) -> Any:
    """Render ``{{field}}`` placeholders inside a JSON template safely."""
    if not template_str or not template_str.strip():
        return None
    rendered = template_str
    context = dict(input_data or {})
    context.setdefault("job_id", job_id)
    context.setdefault("model_name", model_row.get("upstream_model_name") or model_row.get("model_name") or "")

    def _repl(match: re.Match) -> str:
        key = match.group(1).strip()
        val = context.get(key, "")
        if isinstance(val, (dict, list, int, float, bool)):
            # If placeholder is unquoted in JSON, emit JSON literal; if inside quotes, escape inner string
            return json.dumps(val)[1:-1] if isinstance(val, str) else json.dumps(val)
        # Escape string safely for JSON string interpolation
        return json.dumps(str(val))[1:-1]

    rendered = re.sub(r"\{\{\s*([a-zA-Z0-9_.-]+)\s*\}\}", _repl, rendered)
    return json.loads(rendered)


def build_upstream_request(
    model_row: Dict[str, Any],
    input_data: Dict[str, Any],
    *,
    job_id: str = "probe",
    user_id: Optional[int] = None,
    project_id: Optional[int] = None,
) -> Tuple[str, Dict[str, str], Dict[str, Any]]:
    """Construct ``(url, headers, json_payload)`` for the configured ``endpoint_mode``."""
    input_data = coerce_schema_inputs(model_row, input_data)
    raw_url = (model_row.get("worker_endpoint_url") or "").strip()
    url = validate_endpoint_url(raw_url, allow_private=True)
    mode = (model_row.get("endpoint_mode") or "direct_http").strip().lower()
    auth_type = (model_row.get("auth_type") or "none").strip().lower()
    auth_header = (model_row.get("auth_header_name") or "Authorization").strip() or "Authorization"

    api_key = open_endpoint_key(model_row.get("upstream_api_key_enc"))
    if not api_key and mode == "nvidia_nim":
        # The shared NVIDIA key may only go to NVIDIA: any user can register a URL here.
        from .nim_endpoints import is_nvidia_url

        if is_nvidia_url(url):
            api_key = resolve_nvidia_api_key(user_id=user_id)

    headers: Dict[str, str] = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": f"Phonos-BYOM/1.0 ({mode})",
    }
    headers.update(sanitize_custom_headers(model_row.get("custom_headers_json") or "{}"))

    # Attach internal attribution + idempotency headers ONLY when targeting a local FyreFly Cloud forwarder
    # (the forwarder strips X-Phonos-* before sending upstream to the relay).
    try:
        from . import fyrefly_cloud_client as fcc

        is_fwd = fcc.is_forwarder_url(url)
    except Exception:  # noqa: BLE001
        is_fwd = False
    if is_fwd:
        if job_id and job_id not in ("probe", "test-probe", "health-probe"):
            headers.setdefault("X-Phonos-Job-Id", str(job_id)[:128])
        if user_id is not None and str(user_id).strip().isdigit():
            headers.setdefault("X-Phonos-User-Id", str(int(user_id)))
        if project_id is not None and str(project_id).strip().isdigit():
            headers.setdefault("X-Phonos-Project-Id", str(int(project_id)))
        if not any(k.lower() == "idempotency-key" for k in headers):
            headers["Idempotency-Key"] = f"byom-{job_id}-{uuid.uuid4().hex[:8]}"

    if api_key and auth_type != "none":
        if auth_type == "x-api-key":
            headers["X-API-Key"] = api_key
        elif auth_type == "custom_header" and auth_header.lower() not in FORBIDDEN_CUSTOM_HEADERS:
            headers[auth_header] = api_key
        else:
            headers["Authorization"] = f"Bearer {api_key}"
    elif api_key and mode in ("nvidia_nim", "openai_compat", "huggingface"):
        headers["Authorization"] = f"Bearer {api_key}"

    custom_tmpl = (model_row.get("request_template_json") or "").strip()
    if custom_tmpl:
        payload = _render_request_template(custom_tmpl, input_data, model_row, job_id)
    elif mode == "openai_compat":
        if not url.endswith("/chat/completions"):
            url = url.rstrip("/") + "/chat/completions"
        upstream_model = (model_row.get("upstream_model_name") or "").strip() or "default"
        prompt_text = input_data.get("prompt") or json.dumps(input_data, indent=2)
        payload = {
            "model": upstream_model,
            "messages": [
                {"role": "system", "content": f"You are executing scientific model '{model_row.get('model_name')}'. Return structured scientific output."},
                {"role": "user", "content": str(prompt_text)},
            ],
            "temperature": float(input_data.get("temperature", 0.2)),
        }
    elif mode == "huggingface":
        inputs_val = input_data.get("inputs") or input_data.get("sequence") or input_data.get("smiles") or input_data
        payload = {"inputs": inputs_val}
        if "parameters" in input_data and isinstance(input_data["parameters"], dict):
            payload["parameters"] = input_data["parameters"]
    elif mode == "nvidia_nim":
        payload = dict(input_data)
    else:
        # direct_http standard contract (also passes top-level input fields for simple FastAPI servers)
        payload = {
            "job_id": job_id,
            "model_id": model_row.get("model_id") or model_row.get("id"),
            "model_name": model_row.get("model_name"),
            "input_data": input_data,
            **input_data,
        }

    return url, headers, payload


def _retry_after_s(resp: Any, attempt: int) -> float:
    try:
        raw = resp.headers.get("Retry-After") if getattr(resp, "headers", None) else None
        if raw is not None:
            wait = float(str(raw).strip())
            if wait > 0:
                return min(30.0, max(1.0, wait))
    except (TypeError, ValueError):
        pass
    return min(30.0, float(2 ** attempt))


def invoke_upstream_sync(
    model_row: Dict[str, Any],
    input_data: Dict[str, Any],
    *,
    job_id: str = "probe",
    user_id: Optional[int] = None,
    project_id: Optional[int] = None,
    timeout_s: int = 180,
    max_retries: int = 4,
) -> Dict[str, Any]:
    """Invoke the custom endpoint synchronously (including NVCF 202 polling for ``nvidia_nim``).

    Safely retries transient ``ConnectionError`` (healing loopback FyreFly forwarders) and HTTP ``429``/``503``.
    Never retries ``ReadTimeout`` or ``504`` to avoid duplicating running GPU inference.
    """
    url, headers, payload = build_upstream_request(
        model_row, input_data, job_id=job_id, user_id=user_id, project_id=project_id,
    )
    mode = (model_row.get("endpoint_mode") or "direct_http").strip().lower()
    t0 = time.monotonic()
    read_to = max(20, int(timeout_s))
    attempts = max(1, int(max_retries))
    try:
        from . import fyrefly_cloud_client as fcc

        is_fwd = fcc.is_forwarder_url(url)
    except Exception:  # noqa: BLE001
        is_fwd = False

    resp = None
    for attempt in range(1, attempts + 1):
        try:
            resp = requests.post(url, json=payload, headers=headers, timeout=(15, read_to))
        except requests.exceptions.ConnectionError as exc:
            if attempt >= attempts:
                raise
            logger.warning("Custom endpoint connection error for job %s (%s, attempt %d/%d): %s",
                           job_id, url, attempt, attempts, exc)
            if is_fwd:
                try:
                    from . import inprocess_runner

                    inprocess_runner.wait_for_endpoint(None, job_id, timeout=min(30.0, float(read_to)), url=url)
                except Exception:  # noqa: BLE001
                    time.sleep(min(10.0, float(2 * attempt)))
            else:
                time.sleep(min(10.0, float(2 * attempt)))
            continue
        if resp.status_code in (429, 503) and attempt < attempts:
            wait = _retry_after_s(resp, attempt)
            logger.warning("Custom endpoint returned HTTP %s for job %s (attempt %d/%d); retrying in %.1fs",
                           resp.status_code, job_id, attempt, attempts, wait)
            time.sleep(wait)
            continue
        break

    # Handle NVIDIA NIM / NVCF 202 Accepted async polling automatically
    if mode == "nvidia_nim" and resp.status_code == 202:
        req_id = resp.headers.get("nvcf-reqid") or resp.headers.get("NVCF-REQID")
        status_base = os.environ.get("NVIDIA_STATUS_URL", "https://api.nvcf.nvidia.com/v2/nvcf/pexec/status").rstrip("/")
        deadline = time.monotonic() + max(60, int(timeout_s))
        poll_headers = {k: v for k, v in headers.items() if k.lower() in ("authorization", "accept")}
        while req_id and time.monotonic() < deadline:
            time.sleep(3.0)
            poll_resp = requests.get(f"{status_base}/{req_id}", headers=poll_headers, timeout=30)
            if poll_resp.status_code == 202:
                continue
            resp = poll_resp
            break
        if resp.status_code == 202:
            raise TimeoutError(f"NVIDIA NIM request {req_id} did not complete within {int(timeout_s)}s (still HTTP 202).")

    latency_ms = int((time.monotonic() - t0) * 1000)
    if not resp.ok:
        snippet = (resp.text or "")[:600]
        raise RuntimeError(f"Endpoint returned HTTP {resp.status_code}: {snippet}")

    ctype = (resp.headers.get("Content-Type") or "").lower()
    if "json" in ctype:
        body: Any = resp.json()
    else:
        try:
            body = resp.json()
        except Exception:
            body = resp.text

    out_path = (model_row.get("response_output_path") or "").strip()
    if not out_path and mode == "openai_compat" and isinstance(body, dict):
        out_path = "choices.0.message.content"
    extracted = _extract_dot_path(body, out_path) if out_path else body
    sidecar_metadata = _extract_sidecar_metadata(body, out_path)
    content_text, ext = _detect_bio_payload(extracted, preferred_ext=model_row.get("output_format") or "json")

    return {
        "ok": True,
        "status_code": resp.status_code,
        "latency_ms": latency_ms,
        "extension": ext,
        "content": content_text,
        "metadata": sidecar_metadata,
        "raw_preview": (content_text or "")[:1200],
    }


def probe_custom_endpoint(model_row: Dict[str, Any], sample_input: Optional[Dict[str, Any]] = None, user_id: Optional[int] = None) -> Dict[str, Any]:
    """Test reachability & schema execution of a custom model endpoint."""
    raw_url = (model_row.get("worker_endpoint_url") or "").strip()
    if not raw_url:
        return {"ok": False, "error": "No worker_endpoint_url configured."}
    try:
        url = validate_endpoint_url(raw_url, allow_private=True)
    except ValueError as ve:
        return {"ok": False, "error": str(ve)}

    if sample_input:
        try:
            res = invoke_upstream_sync(model_row, sample_input, job_id="test-probe", user_id=user_id, timeout_s=45, max_retries=1)
            return {
                "ok": True,
                "mode": model_row.get("endpoint_mode") or "direct_http",
                "status_code": res["status_code"],
                "latency_ms": res["latency_ms"],
                "detected_format": res["extension"],
                "preview": res["raw_preview"],
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    # Lightweight connectivity probe (HEAD/GET health check)
    t0 = time.monotonic()
    try:
        _, headers, _ = build_upstream_request(model_row, {}, job_id="health-probe", user_id=user_id)
        resp = requests.get(url, headers=headers, timeout=10)
        ms = int((time.monotonic() - t0) * 1000)
        # 200, 405 Method Not Allowed, or 422 Unprocessable Entity all prove the HTTP endpoint is live!
        reachable = resp.status_code in (200, 201, 204, 400, 405, 415, 422)
        return {
            "ok": reachable,
            "status_code": resp.status_code,
            "latency_ms": ms,
            "detail": f"Endpoint responded with HTTP {resp.status_code} ({ms} ms)." if reachable else f"HTTP {resp.status_code}: {(resp.text or '')[:200]}",
        }
    except Exception as exc:
        return {"ok": False, "error": f"Connection failed: {exc}"}


MAX_JOB_TIMEOUT_S = 4 * 3600


def _job_timeout_s(model_row: Dict[str, Any]) -> int:
    """Read timeout for one job: three times the model's estimated runtime, within [30 s, 4 h].

    The old ceiling of 30 minutes cut off the slow Model Library models (AlphaFold 3 is estimated at
    an hour, AlphaFold2 and OpenFold3 at half an hour) while their containers were still working.
    FyreFly Cloud forwarder URLs also receive a cold-start floor (>= COLD_START_WAIT, 2700 s) so fast
    models (P2Rank, ESM-2, LigandMPNN, Foldseek, Chai-1, OmegaFold, GNINA) never time out mid-GPU boot.
    """
    try:
        est = int(model_row.get("estimated_runtime_seconds") or 180)
    except (TypeError, ValueError):
        est = 180
    base = max(30, min(MAX_JOB_TIMEOUT_S, est * 3))
    url = (model_row.get("worker_endpoint_url") or "").strip()
    if url:
        try:
            from . import fyrefly_cloud_client as fcc

            if fcc.is_forwarder_url(url):
                base = min(MAX_JOB_TIMEOUT_S, base + max(2700, int(fcc.COLD_START_WAIT)))
        except Exception:  # noqa: BLE001
            pass
    return base


def _emit_custom_job_update(
    socketio,
    db,
    *,
    job_id: str,
    project_id: int,
    user_id: int,
    fallback: Dict[str, Any],
    terminal: bool = False,
) -> None:
    """Broadcast a canonical ``job_update`` (``{"job": ...}``) to all project members + creator."""
    if socketio is None:
        return
    payload: Dict[str, Any] = dict(fallback)
    recipients = {int(user_id)}
    try:
        row = db.execute("SELECT * FROM jobs WHERE job_id = %s", (job_id,)).fetchone()
        if row:
            job_dict = dict(row) if hasattr(row, "keys") else {}
            job_dict.pop("job_data", None)
            for k, v in list(job_dict.items()):
                if isinstance(v, datetime):
                    job_dict[k] = v.isoformat()
                elif isinstance(v, (bytes, bytearray, memoryview)):
                    job_dict.pop(k, None)
            payload.update(job_dict)
        if not payload.get("model_name"):
            from .models import get_supported_model_name
            payload["model_name"] = get_supported_model_name(payload.get("model"), db=db)
        if project_id:
            members = db.execute(
                "SELECT user_id FROM project_assignments WHERE project_id = %s",
                (project_id,),
            ).fetchall()
            for m in members or []:
                uid = m["user_id"] if hasattr(m, "keys") else m[0]
                if uid is not None:
                    recipients.add(int(uid))
    except Exception:
        pass

    for rid in recipients:
        try:
            socketio.emit("job_update", {"job": payload}, room=f"user_{rid}")
            if terminal:
                socketio.emit("user_info_update", room=f"user_{rid}")
        except Exception:
            pass


def execute_custom_model_job_async(
    *,
    app,
    socketio,
    job_id: str,
    job_db_id: int,
    project_id: int,
    user_id: int,
    model_row: Dict[str, Any],
    input_data: Dict[str, Any],
) -> None:
    """Spawn a real OS background thread to execute a direct custom model job and persist outputs."""
    try:
        import eventlet.patcher
        real_threading = eventlet.patcher.original("threading")
    except Exception:
        import threading as real_threading

    canonical_model = f"user-model-{model_row['id']}" if model_row.get("id") else ""
    model_display_name = model_row.get("model_name") or canonical_model

    def _runner() -> None:
        from .database import get_db

        try:
            with app.app_context():
                db = get_db()
                db.execute(
                    "UPDATE jobs SET status = 'running', updated_at = CURRENT_TIMESTAMP "
                    "WHERE job_id = %s AND status NOT IN ('completed', 'failed')",
                    (job_id,),
                )
                db.execute(
                    "UPDATE external_job_queue SET status = 'processing', updated_at = CURRENT_TIMESTAMP "
                    "WHERE job_id = %s AND status NOT IN ('completed', 'failed')",
                    (job_db_id,),
                )
                db.commit()
                _emit_custom_job_update(
                    socketio,
                    db,
                    job_id=job_id,
                    project_id=project_id,
                    user_id=user_id,
                    fallback={
                        "job_id": job_id,
                        "status": "running",
                        "project_id": project_id,
                        "model": canonical_model,
                        "model_name": model_display_name,
                    },
                    terminal=False,
                )
        except Exception as exc:
            logger.warning("Could not mark custom job %s running: %s", job_id, exc)

        timeout_s = _job_timeout_s(model_row)
        try:
            with app.app_context():
                call_input = resolve_file_inputs(get_db(), model_row, input_data, project_id)
            endpoint_url = (model_row.get("worker_endpoint_url") or "").strip()
            if endpoint_url:
                try:
                    from . import fyrefly_cloud_client as fcc
                    from . import inprocess_runner

                    if fcc.is_forwarder_url(endpoint_url):
                        inprocess_runner.wait_for_endpoint(None, job_id, timeout=180.0, app=app, url=endpoint_url)
                except Exception:  # noqa: BLE001
                    pass
            res = invoke_upstream_sync(
                model_row,
                call_input,
                job_id=job_id,
                user_id=user_id,
                project_id=project_id,
                timeout_s=timeout_s,
            )
            ext = res["extension"]
            out_dir = Path(app.config.get("JOB_OUTPUT_DIR") or getattr(Config, "JOB_OUTPUT_DIR", "job_outputs"))
            out_dir.mkdir(parents=True, exist_ok=True)
            filename = f"{job_id}.{ext}"
            out_path = out_dir / filename
            out_path.write_text(res["content"], encoding="utf-8")
            fsize = out_path.stat().st_size
            exec_sec = round((res.get("latency_ms") or 0) / 1000.0, 3)
            msg_dict: Dict[str, Any] = {
                "format": ext,
                "output_file": filename,
                "latency_ms": res.get("latency_ms") or 0,
            }
            sidecar_meta = res.get("metadata") or {}
            if isinstance(sidecar_meta, dict) and sidecar_meta:
                meta_filename = f"{job_id}_metadata.json"
                try:
                    (out_dir / meta_filename).write_text(json.dumps(sidecar_meta, indent=2), encoding="utf-8")
                    msg_dict["metadata_file"] = meta_filename
                except OSError as meta_exc:
                    logger.warning("Could not persist sidecar metadata for %s: %s", job_id, meta_exc)
                # Keep inline metadata compact so jobs.message stays small
                compact_meta = json.dumps(sidecar_meta)
                if len(compact_meta) <= 16000:
                    msg_dict["metadata"] = sidecar_meta
            msg_payload = json.dumps(msg_dict)

            with app.app_context():
                from .listeners import _clear_job_progress

                db = get_db()
                cur_done = db.execute(
                    """
                    UPDATE jobs
                    SET status = 'completed',
                        output_file = %s,
                        output_file_size = %s,
                        execution_time = %s,
                        message = %s,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE job_id = %s AND status NOT IN ('completed', 'failed', 'cancelled', 'canceled')
                    """,
                    (filename, fsize, exec_sec, msg_payload, job_id),
                )
                if getattr(cur_done, "rowcount", 1) == 0:
                    db.rollback()
                    logger.info("Custom endpoint job %s already terminal/cancelled; skipping completed overwrite", job_id)
                    return
                _clear_job_progress(db, job_id)
                db.execute(
                    "UPDATE external_job_queue SET status = 'completed', completed_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP WHERE job_id = %s",
                    (job_db_id,),
                )
                db.execute(
                    "UPDATE user_models SET total_jobs_run = COALESCE(total_jobs_run, 0) + 1, last_used_at = CURRENT_TIMESTAMP WHERE id = %s",
                    (model_row["id"],),
                )
                db.commit()
                try:
                    from .analytics import track_event
                    track_event(
                        user_id=user_id,
                        event_type="job_completed",
                        compute_time=exec_sec,
                        project_id=project_id,
                        job_id=job_db_id,
                        metadata={
                            "model": canonical_model,
                            "model_name": model_display_name,
                        },
                    )
                except Exception as track_exc:
                    logger.debug("Could not record analytics for custom job %s: %s", job_id, track_exc)

                _emit_custom_job_update(
                    socketio,
                    db,
                    job_id=job_id,
                    project_id=project_id,
                    user_id=user_id,
                    fallback={
                        "job_id": job_id,
                        "status": "completed",
                        "output_file": filename,
                        "output_file_size": fsize,
                        "execution_time": exec_sec,
                        "project_id": project_id,
                        "model": canonical_model,
                        "model_name": model_display_name,
                    },
                    terminal=True,
                )
            logger.info("Custom endpoint job %s completed (%s, %d ms)", job_id, filename, res["latency_ms"])
        except Exception as exc:
            logger.error("Custom endpoint job %s failed: %s", job_id, exc)
            try:
                with app.app_context():
                    from .listeners import _clear_job_progress

                    db = get_db()
                    cur_fail = db.execute(
                        "UPDATE jobs SET status = 'failed', message = %s, updated_at = CURRENT_TIMESTAMP "
                        "WHERE job_id = %s AND status NOT IN ('completed', 'failed', 'cancelled', 'canceled')",
                        (str(exc)[:1000], job_id),
                    )
                    if getattr(cur_fail, "rowcount", 1) == 0:
                        db.rollback()
                        return
                    _clear_job_progress(db, job_id)
                    db.execute(
                        "UPDATE external_job_queue SET status = 'failed', completed_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP WHERE job_id = %s",
                        (job_db_id,),
                    )
                    db.commit()
                    _emit_custom_job_update(
                        socketio,
                        db,
                        job_id=job_id,
                        project_id=project_id,
                        user_id=user_id,
                        fallback={
                            "job_id": job_id,
                            "status": "failed",
                            "message": str(exc)[:500],
                            "error": str(exc)[:500],
                            "project_id": project_id,
                            "model": canonical_model,
                            "model_name": model_display_name,
                        },
                        terminal=True,
                    )
            except Exception:
                pass

    t = real_threading.Thread(target=_runner, daemon=True, name=f"byom-{job_id[:8]}")
    t.start()
