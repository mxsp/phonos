"""Helper for the SegmentNT Studio official Phonos add-on (/api/addons/v1/segmentnt/*).

The add-on page (``addons/segmentnt-studio``) is a sandboxed iframe and can only talk to Phonos through the
add-on API. Library models run as managed "custom models", which the generic add-on job endpoint does not
reach, so this module (like ``cellgemma_addon``) forwards one request to the deployed SegmentNT container and
stores the answer as a finished job in the project. A run can outlast one HTTP request (a CPU needs minutes
for a long sequence), so it starts in a background thread and the page polls ``run_status``.

* input  -> a DNA sequence (A, C, G, T), a probability threshold and a minimum segment length.
* output -> the container's answer: 14 genomic elements as per-base probabilities (``tracks``) and the called
  ``segments`` (1-based, inclusive), plus a BED and a CSV file when it is saved as a job.
"""
from __future__ import annotations

import csv
import io
import json
import os
import re
import time
import urllib.error
import urllib.request
import uuid
from typing import Any, Optional

MODEL_ID = "segmentnt"
API_PATH = "/biology/instadeep/segmentnt/segment"
MAX_BASES = 50_000          # the container enforces its own (smaller) limit; this only bounds the request body
RUN_TIMEOUT_S = 900
_DNA = re.compile(r"^[ACGTU]+$")


def endpoint_url(db) -> str:
    """The SegmentNT URL: the Model Library deployment, else ``PHONOS_SEGMENTNT_URL``; empty when there is none."""
    url = ""
    try:
        from .model_deploy import active_custom_urls

        url = (active_custom_urls(db).get(MODEL_ID) or "").strip()
    except Exception:  # noqa: BLE001 - Model Library tables may not exist on a fresh install
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
    if not url:
        base = (os.environ.get("PHONOS_SEGMENTNT_URL") or "").strip().rstrip("/")
        if base:
            url = base if base.endswith(API_PATH) else base + API_PATH
    return url


def _base(url: str) -> str:
    return url[: -len(API_PATH)] if url.endswith(API_PATH) else url.rsplit("/biology/", 1)[0]


def status(db) -> dict[str, Any]:
    """``ready`` / ``loading`` / ``offline`` (plus a message) for the add-on's header."""
    url = endpoint_url(db)
    if not url:
        return {"state": "offline", "message": "SegmentNT is not deployed. Deploy it in Server Settings, Model Library."}
    from .model_deploy import probe_status

    code, body = probe_status(_base(url), timeout=2.0)
    if code is not None and 200 <= code < 300:
        return {"state": "ready", "message": "", "hardware": body.get("hardware", {})}
    if code == 503:
        return {"state": "loading", "message": str(body.get("detail") or body.get("error") or "The model is loading.")}
    return {"state": "offline", "message": "The SegmentNT server did not answer."}


def clean_request(body: dict[str, Any]) -> dict[str, Any]:
    """Validate what the page sent and return the container's request body."""
    raw = body.get("sequence")
    if isinstance(raw, str) and raw.lstrip().startswith(">"):  # a pasted FASTA record: the first one
        records = [r for r in re.split(r"(?m)^>.*$", raw) if r.strip()]
        raw = records[0] if records else ""
    seq = "".join(str(raw or "").split()).upper()
    if not seq:
        raise ValueError("Paste a DNA sequence.")
    if not _DNA.match(seq):
        raise ValueError("The sequence must be DNA made of A, C, G and T only (N bases are not supported).")
    if len(seq) > MAX_BASES:
        raise ValueError(f"The sequence is too long ({len(seq):,} bases).")
    out: dict[str, Any] = {"sequence": seq.replace("U", "T"), "include_tracks": True}
    for key, lo, hi, cast in (("threshold", 0.01, 0.99, float), ("min_length", 1, 10000, int)):
        value = body.get(key)
        if value in (None, ""):
            continue
        try:
            number = cast(value)
        except (TypeError, ValueError):
            raise ValueError(f"'{key}' must be a number.") from None
        if not lo <= number <= hi:
            raise ValueError(f"'{key}' must be between {lo} and {hi}.")
        out[key] = number
    return out


class SegmentNTError(Exception):
    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.status = status


def call_container(url: str, request_body: dict[str, Any]) -> dict[str, Any]:
    """POST one request to the SegmentNT container and return its answer (raises :class:`SegmentNTError`)."""
    req = urllib.request.Request(url, data=json.dumps(request_body).encode("utf-8"), method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=RUN_TIMEOUT_S) as resp:  # noqa: S310 - admin-configured URL
            result = json.loads(resp.read(64 * 1024 * 1024).decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            payload = json.loads((exc.read(4000) or b"{}").decode("utf-8", "replace"))
            detail = str(payload.get("detail") or payload.get("message") or "")
        except Exception:  # noqa: BLE001
            pass
        code = 503 if exc.code == 503 else 400 if exc.code == 422 else 502
        raise SegmentNTError(detail or f"The SegmentNT server answered with HTTP {exc.code}.", code) from exc
    except (urllib.error.URLError, OSError) as exc:
        raise SegmentNTError(f"Could not reach the SegmentNT server: {exc}", 502) from exc
    if not isinstance(result, dict) or not isinstance(result.get("segments"), list):
        raise SegmentNTError("The SegmentNT server returned an unexpected answer.", 502)
    return result


def segments_csv(result: dict[str, Any]) -> str:
    out = io.StringIO()
    w = csv.writer(out, lineterminator="\n")
    w.writerow(["feature", "start", "end", "length", "score", "max_score"])
    for s in result.get("segments") or []:
        w.writerow([s.get("feature"), s.get("start"), s.get("end"), s.get("length"), s.get("score"), s.get("max_score")])
    return out.getvalue()


def segments_bed(result: dict[str, Any], name: str = "sequence") -> str:
    """BED is 0-based and half-open; the segments are 1-based and inclusive."""
    chrom = re.sub(r"[^A-Za-z0-9_.-]+", "_", name).strip("_")[:60] or "sequence"
    lines = []
    for s in result.get("segments") or []:
        score = max(0, min(1000, int(round(float(s.get("score") or 0) * 1000))))
        lines.append(f"{chrom}\t{int(s['start']) - 1}\t{int(s['end'])}\t{s['feature']}\t{score}\t.")
    return "\n".join(lines) + ("\n" if lines else "")


def _real_threading():
    try:
        import eventlet.patcher

        return eventlet.patcher.original("threading")
    except Exception:  # noqa: BLE001
        import threading

        return threading


_ACTIVE: dict[str, dict[str, Any]] = {}  # job_id -> {project_id, status, error, started_at, finished_at}


def _prune() -> None:
    if len(_ACTIVE) <= 24:
        return
    done = sorted(((k, v.get("finished_at") or 0.0) for k, v in _ACTIVE.items() if v["status"] != "processing"),
                  key=lambda item: item[1])
    for k, _ in done[: max(0, len(_ACTIVE) - 24)]:
        _ACTIVE.pop(k, None)


def _log(db, job_id: str, state: str) -> None:
    try:
        db.execute("INSERT INTO job_logs (job_id, status) VALUES (%s, %s)", (job_id, state))
    except Exception:  # noqa: BLE001 - optional table on minimal test DBs
        pass


def _write_outputs(project_dir: str, job_id: str, label: str, result: dict[str, Any]) -> list[dict[str, Any]]:
    os.makedirs(project_dir, exist_ok=True)
    files = {
        f"{job_id}_segmentnt.json": json.dumps(result, ensure_ascii=False).encode("utf-8"),
        f"{job_id}_segments.csv": segments_csv(result).encode("utf-8"),
        f"{job_id}_segments.bed": segments_bed(result, label).encode("utf-8"),
    }
    artifacts = []
    for fname, data in files.items():
        path = os.path.join(project_dir, fname)
        with open(path, "wb") as fh:
            fh.write(data)
        role = "main" if fname.endswith(".json") else ("csv" if fname.endswith(".csv") else "bed")
        artifacts.append({"filename": fname, "path": path, "size": len(data), "role": role})
    return artifacts


def start(app_obj, db, project_id: int, user_id: int, get_safe_project_path_fn, body: dict[str, Any]) -> dict[str, Any]:
    """Validate, insert a ``processing`` job, run the container in a background thread, return at once."""
    from .model_access import denied_message

    denied = denied_message(db, user_id, MODEL_ID)
    if denied:
        raise SegmentNTError(denied, 403)
    request_body = clean_request(body)
    url = endpoint_url(db)
    if not url:
        raise SegmentNTError("SegmentNT is not deployed on this server.", 503)
    proj = db.execute("SELECT id, team_id FROM projects WHERE id = %s", (project_id,)).fetchone()
    if not proj:
        raise ValueError("Project not found")
    team_id = proj["team_id"]
    job_id = str(uuid.uuid4())
    label = (str(body.get("job_name") or "").strip() or "SegmentNT annotation")[:160]
    params = {k: v for k, v in request_body.items() if k not in ("sequence", "include_tracks")}
    preview = request_body["sequence"][:60]
    db.execute(
        """
        INSERT INTO jobs (job_id, project_id, creator_id, name, model, status, sequence, message, policy)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (job_id, project_id, user_id, label, MODEL_ID, "processing",
         f"{preview}{'...' if len(request_body['sequence']) > 60 else ''} ({len(request_body['sequence']):,} bases)",
         "Running SegmentNT...", json.dumps({"job_name": label, "custom_params": params})),
    )
    _log(db, job_id, "processing")
    db.commit()
    _ACTIVE[job_id] = {"project_id": project_id, "status": "processing", "error": None,
                       "started_at": time.time(), "finished_at": None}
    _prune()

    def _worker() -> None:
        from .database import get_db as _get_db

        t0 = time.perf_counter()
        try:
            result = call_container(url, request_body)
            result["request_params"] = params
            elapsed = round(time.perf_counter() - t0, 2)
            result["elapsed_sec"] = elapsed
            with app_obj.app_context():
                wdb = _get_db()
                project_dir = get_safe_project_path_fn(project_id, team_id)
                if not project_dir:
                    raise ValueError("Could not resolve project storage directory")
                artifacts = _write_outputs(project_dir, job_id, label, result)
                main = artifacts[0]
                policy = {"job_name": label, "custom_params": params,
                          "main_output": {"filename": main["filename"], "size": main["size"]}, "artifacts": artifacts}
                wdb.execute(
                    """
                    UPDATE jobs SET status = %s, message = %s, execution_time = %s, policy = %s,
                        output_file = %s, output_file_size = %s, output_display_name = %s,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE job_id = %s
                    """,
                    ("completed", f"SegmentNT: {result.get('segment_count', len(result['segments']))} segments in "
                                  f"{result.get('length', 0):,} bases", float(elapsed), json.dumps(policy),
                     main["path"], main["size"], f"{label}.json", job_id),
                )
                _log(wdb, job_id, "completed")
                wdb.commit()
            _ACTIVE[job_id].update(status="completed", finished_at=time.time())
        except Exception as exc:  # noqa: BLE001
            text = str(exc) or "SegmentNT failed."
            try:
                with app_obj.app_context():
                    wdb = _get_db()
                    wdb.execute("UPDATE jobs SET status = %s, message = %s, execution_time = %s, "
                                "updated_at = CURRENT_TIMESTAMP WHERE job_id = %s",
                                ("failed", text[:1000], round(time.perf_counter() - t0, 2), job_id))
                    _log(wdb, job_id, "failed")
                    wdb.commit()
            except Exception:  # noqa: BLE001
                pass
            _ACTIVE[job_id].update(status="failed", error=text, finished_at=time.time())

    _real_threading().Thread(target=_worker, daemon=True, name=f"segnt-{job_id[:8]}").start()
    return {"status": "processing", "job_id": job_id, "label": label}


def run_status(db, project_id: int, job_id: str) -> dict[str, Any]:
    """Status of one run, with the result once it is completed. Raises ValueError when the run is unknown."""
    row = db.execute(
        "SELECT job_id, name, status, message, execution_time, output_file FROM jobs "
        "WHERE job_id = %s AND project_id = %s AND model = %s", (job_id, project_id, MODEL_ID)).fetchone()
    if not row:
        raise ValueError("Run not found")
    mem = _ACTIVE.get(job_id)
    state = str(row["status"] or "failed")
    out: dict[str, Any] = {"status": state, "job_id": job_id, "label": row["name"] or "",
                           "view_url": f"/view_output/{job_id}"}
    if state == "processing":
        out["elapsed_sec"] = round(time.time() - mem["started_at"], 1) if mem else None
    else:
        out["elapsed_sec"] = float(row["execution_time"] or 0.0)
    if state == "completed":
        path = row["output_file"]
        try:
            with open(path, "r", encoding="utf-8") as fh:
                out["result"] = json.load(fh)
        except Exception:  # noqa: BLE001
            out["status"] = "failed"
            out["error"] = "The result file could not be read."
    elif state == "failed":
        out["error"] = (mem or {}).get("error") or row["message"] or "SegmentNT failed."
    return out
